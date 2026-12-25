FROM node:22-alpine3.25@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
# write proxy target for vite preview to read at runtime
ARG VITE_API_PROXY_TARGET=http://api:8000
RUN printf "VITE_API_PROXY_TARGET=%s\n" "$VITE_API_PROXY_TARGET" > .env.production && npm run build

FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
# Keep the BusyBox runtime packages above Alpine's fixed revision.
RUN apk add --no-cache ca-certificates libstdc++ \
    'busybox>=1.38.0-r12' 'busybox-binsh>=1.38.0-r12' 'ssl_client>=1.38.0-r12'
COPY --from=build /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY --from=build /app/dist ./dist
COPY --from=build /app/.env.production ./.env.production
COPY --from=build /app/node_modules ./node_modules
COPY --from=build /app/package.json ./
COPY scripts/serve-dist.mjs ./scripts/serve-dist.mjs

ENV HOST=0.0.0.0 \
    PORT=3000 \
    VITE_API_PROXY_TARGET=http://api:8000

EXPOSE 3000
CMD ["node", "scripts/serve-dist.mjs"]
