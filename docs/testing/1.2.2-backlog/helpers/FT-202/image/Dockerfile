FROM busybox:stable
ARG BODY=v1
ARG READY_AFTER=0
ENV BODY=$BODY READY_AFTER=$READY_AFTER
COPY start.sh /start.sh
COPY health /www/cgi-bin/health
RUN chmod 755 /www/cgi-bin/health
CMD ["sh", "/start.sh"]
