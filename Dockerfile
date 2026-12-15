# Synapse, pinned to an exact release and its multi-arch index digest. Bump
# both together, deliberately, after CI passes.
FROM docker.io/matrixdotorg/synapse:v1.166.0@sha256:2cdc84f1de4687af89e4b7b1fe7b5f93e0ee7913243b63f79b05319cb6a8f525

# Pin the bundled web client (Cinny) version so builds are reproducible.
ARG CINNY_VERSION=v4.12.8
# sha256 of cinny-${CINNY_VERSION}.tar.gz (GitHub release asset digest).
ARG CINNY_SHA256=70784a4d52b83183b30e79d5cf40cf8c7ce973bf4181cacfa361d8633bb619b5

# The Synapse image is Debian-based, so apt works fine.
# Install Caddy for Host header rewriting (the OpenHost router strips Host
# and sets X-Forwarded-Host; Synapse needs them to match for correct URLs).
# Install Flask for the admin UI. curl is needed to fetch the web client.
RUN apt-get update && \
    apt-get install -y --no-install-recommends caddy curl ca-certificates && \
    apt-get clean && rm -rf /var/lib/apt/lists/* && \
    pip install --no-cache-dir flask==3.1.3 && \
    groupadd -g 1000 host && \
    useradd -u 1000 -g 1000 -m host

# Bundle the Cinny web client as static files served by Caddy when the
# community chat feature is enabled. Downloaded at build time so the image is
# self-contained (no network needed at container start).
RUN mkdir -p /app/webclient && \
    curl -fsSL "https://github.com/cinnyapp/cinny/releases/download/${CINNY_VERSION}/cinny-${CINNY_VERSION}.tar.gz" \
        -o /tmp/cinny.tar.gz && \
    echo "${CINNY_SHA256}  /tmp/cinny.tar.gz" | sha256sum -c - && \
    tar xzf /tmp/cinny.tar.gz -C /tmp && \
    cp -a /tmp/dist/. /app/webclient/ && \
    rm -rf /tmp/cinny.tar.gz /tmp/dist && \
    # Keep the pristine, unconfigured config.json as a template; start.sh renders
    # the live config.json (with this zone's homeserver pinned) into the served dir.
    mv /app/webclient/config.json /app/webclient-config.default.json

# Copy our startup wrapper, Caddyfile template, admin UI, and web client config template
COPY start.sh /app/start.sh
COPY Caddyfile.template /app/Caddyfile.template
COPY admin.py /app/admin.py
COPY webclient-config.template.json /app/webclient-config.template.json
RUN chmod +x /app/start.sh

EXPOSE 3000

ENTRYPOINT []
CMD ["/app/start.sh"]
