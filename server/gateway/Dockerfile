FROM python:3.12-slim
COPY mcp/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY server/gateway/app.py /app/app.py
COPY server/gateway/gateway_pkg /app/gateway_pkg
COPY mcp/fp_harness_pkg /app/mcp/fp_harness_pkg
ENV PORT=9224
EXPOSE 9224
CMD ["python", "-u", "/app/app.py"]
