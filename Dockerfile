FROM debian:trixie-slim AS build

# Install dependencies.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
	--mount=type=cache,target=/var/lib/apt,sharing=locked \
	set -eux; \
	apt-get update; \
	apt-get install -y --no-install-recommends \
		ca-certificates \
		curl \
		gzip \
		libx11-6 \
		libxi6 \
		libxkbcommon-x11-0 \
		libxtst6

# Install cua-spacesd.
RUN set -eux; \
	arch="$(dpkg --print-architecture)"; arch="${arch##*-}"; \
	case "$arch" in \
		'amd64') \
			url='https://github.com/trycua/cua/releases/download/cua-spacesd-v0.24.0/cua-spacesd-linux-x86_64.tar.gz'; \
			;; \
		'arm64') \
			url='https://github.com/trycua/cua/releases/download/cua-spacesd-v0.24.0/cua-spacesd-linux-aarch64.tar.gz'; \
			;; \
	esac; \
	curl -fL -o /tmp/cua-spacesd.tar.gz "$url"; \
	tar -xzf /tmp/cua-spacesd.tar.gz -C /usr/local/bin cua-spacesd; \
	rm /tmp/cua-spacesd.tar.gz

# VLM bridge runtime: python3 for the bridge, ffmpeg to grab the X display.
RUN set -eux; \
	apt-get update; \
	apt-get install -y --no-install-recommends \
		python3 \
		ffmpeg; \
	rm -rf /var/lib/apt/lists/*

COPY vlm-bridge.py /usr/local/bin/vlm-bridge.py
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/vlm-bridge.py /usr/local/bin/entrypoint.sh

ENTRYPOINT [ "/usr/local/bin/entrypoint.sh" ]
