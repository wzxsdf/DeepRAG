# DeepRAG 前端镜像(20261204) — node构建vite产物 → nginx托管静态 + /api反代到api服务
# 同源反代后浏览器无跨域(API_CORS_ORIGINS无需额外配置)
FROM node:22-alpine AS build

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM nginx:alpine
COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 80
