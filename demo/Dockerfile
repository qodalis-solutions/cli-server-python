# The ten bundled themes of the site plugin: packed by the engine's command line (needs Node 20+) from the themes/ folder of its npm
# package @qodalis/site-engine. The build fails when they cannot be packed, so a clean checkout builds a demo that seeds.
# CI passes the version the release manager pinned (SITE_ENGINE_VERSION in .github/workflows/publish.yml).
FROM node:22-slim AS themes
ARG SITE_ENGINE_VERSION=3.6.1
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
WORKDIR /engine
RUN npm install --no-save --no-package-lock --ignore-scripts "@qodalis/site-engine@${SITE_ENGINE_VERSION}"
COPY plugins/site/scripts/pack_themes.py /work/plugins/site/scripts/pack_themes.py
RUN python3 /work/plugins/site/scripts/pack_themes.py --engine /engine/node_modules/@qodalis/site-engine --out /themes

FROM python:3.12-slim
WORKDIR /app

COPY packages/abstractions/ packages/abstractions/
RUN pip install --no-cache-dir ./packages/abstractions

RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm \
    && rm -rf /var/lib/apt/lists/*

COPY plugins/ plugins/
COPY --from=themes /themes/ plugins/site/qodalis_server_site/bundled_themes/

# Copy the Qodalis Console into the admin plugin before installing
RUN cd plugins/admin && npm init -y && npm install @qodalis/console \
    && python3 scripts/copy_console.py \
    && rm -rf node_modules package.json package-lock.json

# The Console's pages of the plugins (the Site page and the others, as the wheels of publish.yml embed them) from the npm packages of the Console
# modules (@qodalis/console-module-*): copied into each plugin before it is installed
RUN set -e; \
    for plugin in jobs audit weather docker filesystem data-explorer flows tasks ai site databases content messaging; do \
        npm install --no-save --no-package-lock --ignore-scripts --prefix plugins/$plugin @qodalis/console-module-$plugin; \
        python3 plugins/$plugin/scripts/copy_console.py; \
        rm -rf plugins/$plugin/node_modules; \
    done; \
    npm install --no-save --no-package-lock --ignore-scripts --prefix plugins/users @qodalis/console-module-tokens @qodalis/console-module-users; \
    python3 plugins/users/scripts/copy_console.py; \
    rm -rf plugins/users/node_modules

# The Console's Reports page into the reports package (until @qodalis/console-module-reports is published the install
# fails and the image simply has no Reports page)
RUN cd plugins/reports && (npm install --no-save --no-package-lock --ignore-scripts @qodalis/console-module-reports || true) \
    && python3 scripts/copy_console.py; rm -rf node_modules

# Portal site: TEMPORARY SKIP while @qodalis/server-portal is not published
# on npm. Once it is, embed the site and build the portal wheel instead of the
# editable install below:
#   RUN cd plugins/portal && npm install && python3 scripts/copy_portal.py \
#       && rm -rf node_modules package-lock.json
#   RUN pip install --no-cache-dir ./plugins/portal

RUN pip install --no-cache-dir ./plugins/filesystem \
    && pip install --no-cache-dir ./plugins/filesystem-json \
    && pip install --no-cache-dir ./plugins/databases \
    && pip install --no-cache-dir ./plugins/filesystem-sqlite \
    && (pip install --no-cache-dir ./plugins/filesystem-s3 || true) \
    && pip install --no-cache-dir ./plugins/weather \
    && pip install --no-cache-dir ./plugins/docker \
    && pip install --no-cache-dir ./plugins/jobs \
    && pip install --no-cache-dir ./plugins/content \
    && pip install --no-cache-dir ./plugins/site \
    && pip install --no-cache-dir ./plugins/reports ./plugins/reports-xlsx ./plugins/reports-pdf \
    && pip install --no-cache-dir httpx \
    && pip install --no-cache-dir ./plugins/messaging ./plugins/messaging-smtp ./plugins/messaging-resend ./plugins/messaging-fcm ./plugins/messaging-telegram \
    && pip install --no-cache-dir ./plugins/flows ./plugins/tasks ./plugins/ai ./plugins/ai-ollama ./plugins/ai-openai ./plugins/ai-anthropic \
    && pip install --no-cache-dir ./plugins/audit \
    && pip install --no-cache-dir ./plugins/users ./plugins/identity ./plugins/identity-github \
    && pip install --no-cache-dir ./plugins/secrets-hashicorp ./plugins/secrets-aws ./plugins/secrets-azure \
    && pip install --no-cache-dir ./plugins/data-explorer \
    && pip install --no-cache-dir ./plugins/data-explorer-sql \
    && pip install --no-cache-dir ./plugins/data-explorer-mongo \
    && pip install --no-cache-dir ./plugins/data-explorer-postgres \
    && pip install --no-cache-dir ./plugins/data-explorer-mysql \
    && pip install --no-cache-dir ./plugins/data-explorer-mssql \
    && pip install --no-cache-dir ./plugins/data-explorer-redis \
    && pip install --no-cache-dir ./plugins/data-explorer-elasticsearch \
    && pip install --no-cache-dir ./plugins/admin \
    && pip install --no-cache-dir ./plugins/public-api \
    && pip install --no-cache-dir ./plugins/docs \
    && pip install --no-cache-dir ./plugins/config-redis \
    && pip install --no-cache-dir ./plugins/events-database \
    && pip install --no-cache-dir ./plugins/events-rabbitmq \
    && pip install --no-cache-dir ./plugins/cache-redis \
    && pip install --no-cache-dir ./plugins/logs-seq

# TEMPORARY (see above): the portal plugin without its site, installed editable
# (a wheel build refuses without the site). The demo's portal then logs
# "[qd] portal site not found; the portal is not served" and serves nothing.
RUN pip install --no-cache-dir -e ./plugins/portal

COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN pip install --no-cache-dir .

COPY demo/ demo/

ENV PORT=8048
# PDF and PNG export need a Chromium (as on the Node demo, the image does not carry one): install it with
# `playwright install --with-deps chromium`, or mount one and set QD_DEMO_CHROMIUM=/path/to/chromium
ENV HOST=0.0.0.0
EXPOSE 8048

CMD ["python", "demo/main.py"]
