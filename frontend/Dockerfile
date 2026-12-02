FROM node:22-alpine AS build
WORKDIR /app
COPY frontend/package*.json ./
RUN npm ci
COPY frontend ./
RUN npm run build
FROM nginx:stable-alpine
COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
RUN chown -R nginx:nginx /var/cache/nginx && sed -i -e 's@/var/run/nginx.pid@/tmp/nginx.pid@' -e 's@/run/nginx.pid@/tmp/nginx.pid@' /etc/nginx/nginx.conf
USER nginx

