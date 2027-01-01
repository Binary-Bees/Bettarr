FROM python:3.13-alpine
COPY app/ /app/
RUN chmod -R a+rX /app
ENV DATA_DIR=/config PYTHONDONTWRITEBYTECODE=1
RUN mkdir /config && chown 1000:1000 /config
USER 1000:1000
EXPOSE 8095
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8095/healthz', timeout=4)"
CMD ["python", "/app/app.py"]
