FROM node:22-alpine AS build

WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./frontend/
RUN npm --prefix frontend ci
COPY frontend/ ./frontend/
COPY nyx/settings/ ./nyx/settings/
WORKDIR /app/frontend
RUN npm run build

FROM caddy:2-alpine

COPY --from=build /app/frontend/dist /srv
COPY frontend/Caddyfile /etc/caddy/Caddyfile

EXPOSE 8080
