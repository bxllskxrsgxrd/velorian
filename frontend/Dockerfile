FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
ARG VITE_API_BASE_URL=/api
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
RUN npm run build

FROM nginx:1.29-alpine@sha256:5616878291a2eed594aee8db4dade5878cf7edcb475e59193904b198d9b830de
ARG APP_REVISION=development
LABEL org.opencontainers.image.revision=$APP_REVISION
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY proxy_params_alpha /etc/nginx/proxy_params_alpha
COPY nginx-main.conf /etc/nginx/nginx.conf
COPY --chmod=755 40-alpha-log-rotation.sh /docker-entrypoint.d/40-alpha-log-rotation.sh
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 443
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=3 CMD wget -q -O /dev/null http://127.0.0.1:8080/health/ready
