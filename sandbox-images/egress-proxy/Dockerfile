# BuildFix sandbox egress proxy (SPEC §3.6): CONNECT-only, PyPI allowlist, no credentials.
# Run with: read-only root, cap_drop=ALL, no-new-privileges, nobody user (see docker-compose.yml).
FROM python:3.12-slim
COPY proxy.py /proxy/proxy.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PROXY_PORT=3128 PROXY_ALLOWED_HOSTS=pypi.org,files.pythonhosted.org
USER 65534:65534
EXPOSE 3128
CMD ["python", "-I", "/proxy/proxy.py"]
