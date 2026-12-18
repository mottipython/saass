FROM docker:29-cli AS cli

FROM python:3.13-alpine
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
WORKDIR /app
COPY app.py index.html ./
COPY fonts/ fonts/
EXPOSE 8099
HEALTHCHECK --interval=60s --timeout=5s CMD wget -qO- --header "Host: localhost:8099" http://127.0.0.1:8099/api/state >/dev/null || exit 1
CMD ["python", "-u", "app.py"]
