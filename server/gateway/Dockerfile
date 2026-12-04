FROM python:3.12-slim
RUN pip install --no-cache-dir aiohttp
COPY app.py /app/app.py
COPY gateway_pkg /app/gateway_pkg
ENV PORT=9224
EXPOSE 9224
CMD ["python", "-u", "/app/app.py"]
