# syntax=docker/dockerfile:1
FROM python:3.15-slim AS base
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Test tools in their own layer so they cache independently of the source.
FROM base AS testdeps
COPY requirements-test.txt .
RUN pip install --no-cache-dir -r requirements-test.txt

# Build/test stage: `docker build --target test` fails if tests or lint fail.
FROM testdeps AS test
COPY sleepypid/ ./sleepypid/
RUN black --check sleepypid
RUN PYTHONPATH=sleepypid pylint --fail-under=8 sleepypid/sleepypid.py
RUN cd sleepypid && OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 \
    pytest -p no:cacheprovider -n auto --cov=sleepypid --cov-fail-under=86 \
    test_sleepypid.py
RUN pysayme check --behaviour --dist pyserial prometheus_client -- sleepypid

# Runtime stage: the sleepypid daemon. Exposes Prometheus metrics on 9110.
FROM base AS runtime
COPY sleepypid/sleepypid.py ./sleepypid/
EXPOSE 9110
ENTRYPOINT ["python", "sleepypid/sleepypid.py"]
