ARG BASE
FROM ${BASE}
# The plan's unchanged npm example expects a project in /app.
RUN mkdir -p /app && printf '%s\n' '{"name":"example","version":"1.0.0","scripts":{"test":"echo sample-ok"}}' > /app/package.json
