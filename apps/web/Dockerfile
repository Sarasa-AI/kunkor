# syntax=mirror.gcr.io/docker/dockerfile:1
#
# Production image for the Kunkor web app.
#
# `next.config.mjs` sets `output: "standalone"`, so the runtime is the generated
# `.next/standalone/server.js` — NOT `npm run dev` (the previous behaviour) and
# not `npm run start`, neither of which serves the standalone build. The image is
# therefore multi-stage: `npm ci` and `npm run build` happen in the builder, and
# the runtime stage receives only the standalone server, its static assets, and
# public files if that directory exists.
#
# The base image is pinned by digest so a rebuilt tag cannot silently change the
# runtime underneath this project.
FROM mirror.gcr.io/library/node:20-alpine@sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293 AS deps

WORKDIR /app

ENV NEXT_TELEMETRY_DISABLED=1

COPY package.json package-lock.json ./

# `npm ci` is required here: it installs exactly the lockfile, so the image and
# CI resolve the same dependency tree. `--omit=dev` is intentionally NOT used —
# `next build` needs the dev dependencies (TypeScript, ESLint config).
#
# Note on Next.js platform binaries: `@next/swc-linux-*` are optional
# dependencies that `npm ci` resolves for the running platform. Because this
# stage runs on linux, the correct binary is installed here and `next build` does
# not need to download anything. Sharing a `node_modules` tree built on another
# OS into this image is what triggers a build-time SWC download, so the image
# must always install its own dependencies.
RUN npm ci --prefer-offline --no-fund


FROM mirror.gcr.io/library/node:20-alpine@sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293 AS builder

WORKDIR /app

ENV NEXT_TELEMETRY_DISABLED=1 \
    NODE_ENV=production

COPY --from=deps /app/node_modules ./node_modules
COPY . .

# `apps/web/public` does not exist in this repository, and `COPY` of a missing
# directory fails the build. Creating it in the builder guarantees the runtime
# stage always has a real source path to copy, without inventing tracked files.
RUN mkdir -p public

RUN npm run build


FROM mirror.gcr.io/library/node:20-alpine@sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293 AS runtime

WORKDIR /app

ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000 \
    HOSTNAME=0.0.0.0

# The image ships no shell tooling beyond the alpine base, so the non-root user
# is created here and owns only what the server must read.
#
# `apk upgrade` pulls the Alpine security updates that already have fixed
# versions published for this base image. Without it the image keeps whatever
# point-in-time packages the pinned digest shipped with, including advisories
# already patched upstream (busybox, libcrypto3, musl, zlib).
RUN apk upgrade --no-cache \
    && addgroup --system --gid 1001 nodejs \
    && adduser --system --uid 1001 --ingroup nodejs nextjs

# `standalone` contains server.js plus a traced, minimal node_modules subset.
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
# Static assets are not traced by the standalone output and must be copied.
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static
# `apps/web/public` does not exist in this repository, so the builder creates an
# empty one; `COPY` of a missing directory would otherwise fail the build.
COPY --from=builder --chown=nextjs:nodejs /app/public ./public

# The runtime only executes `node server.js`, so npm is not needed and is removed
# along with its bundled dependency tree. Beyond shrinking the attack surface,
# this removes a large block of image-scan findings that all come from npm's own
# vendored packages (tar, cross-spawn, sigstore, pacote, glob, …) rather than
# from this application's dependencies. Delete the tool, not the report.
RUN rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx

USER 1001:1001

EXPOSE 3000

# The app's own `/api/healthz` route proxies to the API's `/healthz`. Both are
# offline-safe: neither contacts 9router nor Telegram.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD node -e "fetch('http://127.0.0.1:'+(process.env.PORT||3000)+'/api/healthz').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"

CMD ["node", "server.js"]
