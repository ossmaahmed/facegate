FROM nginx:1.30.9-alpine3.24

RUN apk upgrade --no-cache busybox busybox-binsh ssl_client

RUN rm -f /etc/nginx/conf.d/default.conf
COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 80
