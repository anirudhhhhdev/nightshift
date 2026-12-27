FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY nightshift nightshift
RUN useradd --create-home app
USER app
ENV PYTHONUNBUFFERED=1
# "all" runs the dashboard and a supervised worker together. render.yaml runs them as two services instead.
CMD ["python", "-m", "nightshift", "all"]
