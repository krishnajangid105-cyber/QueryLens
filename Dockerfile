FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY querylens ./querylens
RUN pip install --no-cache-dir .
COPY demo ./demo
EXPOSE 8000
CMD ["uvicorn", "querylens.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
