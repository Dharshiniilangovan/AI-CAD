FROM python:3.11-slim

# OpenCascade (cadquery-ocp) links against libGL even for headless modelling.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# The build context is the package itself.
COPY . /app/cad_mcp
COPY pytest.ini /app/pytest.ini

RUN useradd --create-home cad
USER cad

EXPOSE 8001

CMD ["python", "-m", "cad_mcp.server"]
