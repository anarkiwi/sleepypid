# syntax=docker/dockerfile:1
FROM python:3.15-slim AS arduino
ADD --checksum=sha256:dfc19ec8da960ac5ab8b527a8964ce1ba9252b29bf025971c496efc3294f24c4 \
    https://downloads.arduino.cc/arduino-cli/arduino-cli_1.6.1_Linux_64bit.tar.gz /tmp/cli.tar.gz
RUN tar -C /usr/local/bin -xzf /tmp/cli.tar.gz arduino-cli && \
    pip install --no-cache-dir clang-format
RUN arduino-cli core update-index && arduino-cli core install arduino:avr
RUN arduino-cli lib install "Sleepy Pi 2" PCF8523 Time LowPower_LowPowerLab ArduinoJson CRC32
COPY sleepypi/ /sleepypi/
RUN clang-format --dry-run --Werror --style=LLVM /sleepypi/sleepypi.ino && \
    arduino-cli compile --fqbn arduino:avr:fio --output-dir /out /sleepypi

FROM scratch AS firmware
COPY --from=arduino /out/sleepypi.ino.hex /sleepypi.hex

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
COPY pyproject.toml .
COPY sleepypid/ ./sleepypid/
RUN black --check sleepypid
RUN PYTHONPATH=sleepypid pylint --fail-under=8 sleepypid/sleepypid.py
RUN cd sleepypid && OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 \
    pytest -p no:cacheprovider -n auto --dist=worksteal --cov=sleepypid --cov-fail-under=86 \
    test_sleepypid.py
RUN pysayme check --behaviour

# Runtime stage: the sleepypid daemon. Exposes Prometheus metrics on 9110.
FROM base AS runtime
COPY sleepypid/sleepypid.py ./sleepypid/
EXPOSE 9110
ENTRYPOINT ["python", "sleepypid/sleepypid.py"]
