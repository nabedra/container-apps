FROM busybox:stable
ARG N
RUN echo "image $N" > /id
CMD ["sh", "-c", "trap 'exit 0' TERM INT; echo started; while :; do sleep 1; done"]
