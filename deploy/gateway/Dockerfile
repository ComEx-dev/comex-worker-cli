FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/nginx.conf
COPY edge.conf /etc/nginx/conf.d/edge.conf
RUN rm -f /etc/nginx/conf.d/default.conf
