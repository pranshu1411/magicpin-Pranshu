FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .
COPY vera ./vera
USER 65534
EXPOSE 8080
CMD ["uvicorn", "bot:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log"]
