FROM busybox:stable
ARG TAG=v1
LABEL cor211=$TAG
ENV READY_AFTER=0
COPY start.sh /start.sh
COPY health /www/cgi-bin/health
RUN chmod 755 /www/cgi-bin/health
CMD ["sh", "/start.sh"]
