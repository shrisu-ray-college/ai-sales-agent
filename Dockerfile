FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# start.sh must have Unix line endings even if the repo was checked out on Windows
RUN sed -i 's/\r$//' scripts/start.sh && chmod +x scripts/start.sh
CMD ["scripts/start.sh"]
