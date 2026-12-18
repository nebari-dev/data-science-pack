ARG BASE_IMAGE=ubuntu:24.04
ARG NEBI_IMAGE=""
FROM ${BASE_IMAGE} AS builder
LABEL MAINTAINER="Nebari development team"

# Pinned pixi release; bump deliberately. Must match the version
# used to generate the pixi.lock files in this repo, and be at least the
# version Nebi asks for (0.82.1): Nebi runs this pixi.
ARG PIXI_VERSION=v0.82.1

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    wget \
    bzip2 \
    ca-certificates \
    curl \
    git

COPY scripts /opt/scripts

RUN curl -fsSL https://pixi.sh/install.sh | PIXI_VERSION=${PIXI_VERSION} PIXI_HOME=/usr/local bash
RUN pixi --version | grep -qF "${PIXI_VERSION#v}"

ENV PATH=/opt/scripts:${PATH}

ENV DEFAULT_ENV=default


# ========== jupyterhub install ===========
FROM builder AS jupyterhub

COPY --from=builder /usr/local/bin/pixi /usr/local/bin/pixi
COPY jupyterhub/pixi.toml /opt/jupyterhub/pixi.toml
COPY jupyterhub/pixi.lock /opt/jupyterhub/pixi.lock
RUN --mount=type=cache,target=/root/.cache/rattler/cache,sharing=locked \
    pixi install --manifest-path /opt/jupyterhub/ -e ${DEFAULT_ENV} --locked

COPY jupyterhub /opt/jupyterhub
RUN /opt/jupyterhub/postBuild

WORKDIR /srv/jupyterhub

# So we can actually write a db file here
RUN fix-permissions /srv/jupyterhub

ENV PATH=/opt/jupyterhub/.pixi/envs/${DEFAULT_ENV}/bin:${PATH}

CMD ["jupyterhub", "--config", "/usr/local/etc/jupyterhub/jupyterhub_config.py"]


# ========== jupyterlab base ===========
FROM builder AS intermediate
ENV LANG=C.UTF-8 LC_ALL=C.UTF-8
RUN chmod -R a-w ~
ENV TZ=UTC
# Set timezone
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    locales \
    libnss-wrapper \
    xvfb


# ========== jupyterlab-base install ===========
FROM intermediate AS jupyterlab-base

ARG GPU

ENV CONDA_DIR=/opt/conda \
    DEFAULT_ENV=default \
    LD_LIBRARY_PATH=${GPU:+/usr/local/nvidia/lib64} \
    NVIDIA_PATH=${GPU:+/usr/local/nvidia/bin}

ENV PATH=${GPU:+/usr/local/nvidia/bin:}${PATH}

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglx-mesa0 \
    libxrandr2 \
    libxss1 \
    libxcursor1 \
    libxcomposite1 \
    libasound2t64 \
    libxi6 \
    libxtst6 \
    libfontconfig1 \
    libxrender1 \
    libosmesa6

COPY --from=builder /usr/local/bin/pixi /usr/local/bin/pixi
COPY jupyterlab/pixi.toml /opt/jupyterlab/pixi.toml
COPY jupyterlab/pixi.lock /opt/jupyterlab/pixi.lock
RUN --mount=type=cache,target=/root/.cache/rattler/cache,sharing=locked \
    pixi install --manifest-path /opt/jupyterlab/ -e ${DEFAULT_ENV} --locked

# ========== code-server install ============
ENV PATH=/opt/jupyterlab/.pixi/envs/${DEFAULT_ENV}/share/code-server/bin:${PATH}

COPY jupyterlab /opt/jupyterlab
RUN /opt/jupyterlab/postBuild

ENV LD_LIBRARY_PATH=/usr/local/nvidia/lib64
ENV NVIDIA_PATH=/usr/local/nvidia/bin
ENV PATH=/opt/jupyterlab/.pixi/envs/${DEFAULT_ENV}/bin:${NVIDIA_PATH}:$PATH


# ========== nebi-source (the Nebi client binaries) ===========
# The image that holds the `nebi` CLI and `nebi-web`, Nebi's local web app.
# The chart copies both from its own pinned nebi-web image into each pod at
# start (nebi.image in values.yaml); the copies baked here are what runs when
# that init container is turned off.
# NEBI_IMAGE overrides the default, to bake another build.
FROM ${NEBI_IMAGE:-quay.io/nebari/nebi-web:sha-456fc77} AS nebi-source

# ========== jupyterlab (base + nebi) ===========
FROM jupyterlab-base AS jupyterlab

COPY --from=nebi-source /app/nebi /app/nebi-web /usr/local/libexec/nebi/
# `nebi` on PATH picks the pod's pinned copy or the baked one, and answers
# `nebi workspace list` for the tools that still ask it. nebi-server-token
# and nebi-autoconnect connect Nebi to the team server as the hub's user.
COPY --chmod=755 nebi/bin/nebi nebi/bin/nebi-server-token nebi/bin/nebi-autoconnect /usr/local/bin/

# ========== terminal customization ===========
# Install Starship prompt (multi-arch: amd64/arm64). Colors use ANSI
# names so xterm.js maps them through the JupyterLab terminal palette,
# adapting to both light and dark themes automatically.
ARG STARSHIP_VERSION=1.24.2
RUN curl -fsSL "https://github.com/starship/starship/releases/download/v${STARSHIP_VERSION}/starship-$(uname -m)-unknown-linux-musl.tar.gz" \
    | tar -xz -C /usr/local/bin starship \
    && chmod +x /usr/local/bin/starship

# Install plain Fira Code (no Nerd Font glyphs) for the JupyterLab terminal.
# unzip is from the pixi env; put it on PATH for this RUN.
ARG JLAB_STATIC=/opt/jupyterlab/.pixi/envs/${DEFAULT_ENV}/share/jupyter/lab/static
RUN PATH="/opt/jupyterlab/.pixi/envs/${DEFAULT_ENV}/bin:${PATH}" \
    /opt/scripts/install-firacode.sh "${JLAB_STATIC}"

# Wire the @font-face declarations into the page so xterm.js can use the
# font. Drop the CSS next to the WOFF2 files and add one <link> to index.html.
COPY terminal/firacode.css ${JLAB_STATIC}/fonts/firacode.css
RUN sed -i 's#</head>#<link rel="stylesheet" href="{{ base_url | escape }}static/lab/fonts/firacode.css"></head>#' \
    "${JLAB_STATIC}/index.html"

# ========== IBM Plex Sans (default UI + content font) ===========
# Install woff2 files + @font-face CSS, then point JupyterLab's themes
# at the family via user-settings. NOTE: app-settings/overrides.json
# does NOT work for theme overrides — apputils-extension reads
# `settings.user.overrides` (not `composite.overrides`), so the admin
# override path is bypassed. User-settings is the path that actually
# applies these CSS variables.
RUN PATH="/opt/jupyterlab/.pixi/envs/${DEFAULT_ENV}/bin:${PATH}" \
    /opt/scripts/install-ibm-plex-sans.sh "${JLAB_STATIC}"
COPY terminal/ibm-plex-sans.css ${JLAB_STATIC}/fonts/ibm-plex-sans.css
RUN sed -i 's#</head>#<link rel="stylesheet" href="{{ base_url | escape }}static/lab/fonts/ibm-plex-sans.css"></head>#' \
    "${JLAB_STATIC}/index.html"
RUN mkdir -p /etc/skel/.jupyter/lab/user-settings/@jupyterlab/apputils-extension
COPY terminal/themes-settings.json /etc/skel/.jupyter/lab/user-settings/@jupyterlab/apputils-extension/themes.jupyterlab-settings

COPY terminal/bashrc /etc/skel/.bashrc
COPY terminal/nebari-terminal.sh /etc/profile.d/nebari-terminal.sh
COPY terminal/starship.toml /etc/starship.toml

# Terminal font via user-settings (overrides JupyterLab's hardcoded default).
RUN mkdir -p /etc/skel/.jupyter/lab/user-settings/@jupyterlab/terminal-extension
COPY terminal/terminal-settings.json /etc/skel/.jupyter/lab/user-settings/@jupyterlab/terminal-extension/plugin.jupyterlab-settings

COPY nebi/jupyter_server_config.py /usr/local/etc/jupyter/jupyter_server_config.py
COPY nebi/icons /usr/local/etc/jupyter/icons
