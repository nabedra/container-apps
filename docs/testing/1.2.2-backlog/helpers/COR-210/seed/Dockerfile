# The seeds' pod: `health` passes 5 s after the start, SIGTERM ends it at once.
FROM busybox:stable
ARG APP_VERSION
ENV APP_VERSION=$APP_VERSION
CMD ["sh", "-c", "trap 'exit 0' TERM; mkdir -p /w; (sleep 5; : > /w/health) & httpd -f -p 8080 -h /w & wait $!"]
