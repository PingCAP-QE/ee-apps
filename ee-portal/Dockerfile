# npm ci && npm run build generate dist from the sibling TiBuild contract.
FROM nginx:1.30.6-alpine
COPY nginx.conf /etc/nginx/nginx.conf
COPY dist/ /usr/share/nginx/html/web/
USER 101:101
EXPOSE 8080
ENTRYPOINT ["nginx", "-g", "daemon off;"]
