FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY . /app/
RUN uv pip install --system -e .

EXPOSE 8004

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
  CMD python3 -c "import socket; socket.create_connection(('localhost', 8004), timeout=5).close()"

CMD ["python", "/app/server.py"]
