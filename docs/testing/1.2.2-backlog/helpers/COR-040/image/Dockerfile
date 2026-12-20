FROM busybox:stable
# ballast: random bytes (does not compress), different for every image, so no machine holds its layer
COPY ballast /ballast
COPY app.sh /app.sh
ENTRYPOINT ["sh", "/app.sh"]
