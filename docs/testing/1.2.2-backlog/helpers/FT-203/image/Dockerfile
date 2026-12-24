FROM busybox:stable
ENV MODE=http READY_AFTER=25 STOP_DELAY=15
COPY start.sh /start.sh
COPY health /www/cgi-bin/health
RUN chmod 755 /www/cgi-bin/health
CMD ["sh", "/start.sh"]
