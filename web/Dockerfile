# Built from the repo root so the example spec can be bundled:
#   docker build -f web/Dockerfile .
FROM node:20-alpine AS build
WORKDIR /web
COPY web/package.json ./
RUN npm install --no-audit --no-fund
COPY web/ ./
COPY examples/inventory.json public/examples/inventory.json
RUN npm run build

FROM nginx:1.27-alpine
COPY web/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /web/dist /usr/share/nginx/html
