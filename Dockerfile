# syntax=docker/dockerfile:1
FROM python:3.15-slim AS arduino
ADD --checksum=sha256:dfc19ec8da960ac5ab8b527a8964ce1ba9252b29bf025971c496efc3294f24c4 \
    https://downloads.arduino.cc/arduino-cli/arduino-cli_1.6.1_Linux_64bit.tar.gz /tmp/cli.tar.gz
RUN tar -C /usr/local/bin -xzf /tmp/cli.tar.gz arduino-cli && \
    pip install --no-cache-dir clang-format
RUN arduino-cli core update-index && arduino-cli core install arduino:avr
RUN arduino-cli lib install "Sleepy Pi 2" PCF8523 Time LowPower_LowPowerLab ArduinoJson@6.21.5 CRC32
FROM arduino AS sketch
COPY sleepypi/ /sleepypi/
RUN clang-format --dry-run --Werror --style=LLVM /sleepypi/sleepypi.ino && \
    arduino-cli compile --fqbn arduino:avr:fio --output-dir /out /sleepypi

FROM python:3.13-slim-bookworm AS simulator
RUN apt-get update && apt-get install -y --no-install-recommends g++ libsimavr-dev libelf-dev && \
    rm -rf /var/lib/apt/lists/*
WORKDIR /test
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
ADD --checksum=sha256:a0c17ef4ef3a07a89920de2ed2b6ad628093bc96959d7a126b1740d20940068c \
    https://raw.githubusercontent.com/anarkiwi/sleepypid/07345989f588c348907e533c8644a1156602dd7f/sleepypid/sleepypid.py pinned.py
COPY tests/avr.cpp .
RUN g++ -O2 -I/usr/include/simavr avr.cpp -lsimavr -o avrtest
FROM simulator AS firmware_test
COPY --from=sketch /out/ /out/
COPY sleepypid/sleepypid.py tests/firmware.py .
RUN timeout 120 python firmware.py ./avrtest /out/sleepypi.ino.elf

FROM scratch AS firmware
COPY --from=firmware_test /out/sleepypi.ino.hex /sleepypi.hex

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

FROM python:3.13-slim AS planner_deps
WORKDIR /app
ENV PYTHONPATH=/app/sleepypid OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 OMP_NUM_THREADS=2
COPY requirements.txt .
COPY planner/requirements.txt ./planner/
RUN pip install --no-cache-dir -r requirements.txt -r planner/requirements.txt
FROM planner_deps AS planner_testdeps
COPY requirements-test.txt .
RUN pip install --no-cache-dir -r requirements-test.txt

FROM planner_deps AS planner
COPY sleepypid/sleepypid.py sleepypid/
COPY planner/ planner/
ENTRYPOINT ["python", "-m", "planner.replay"]

FROM planner_testdeps AS planner_test
ENV PYTHONPATH=/app/sleepypid:/app
COPY sleepypid/sleepypid.py sleepypid/
COPY planner/ planner/
RUN black --check planner && pylint --fail-under=9 planner/*.py
RUN python -m pytest -n auto --dist=worksteal --cov=planner.inputs --cov=planner.model --cov=planner.replay --cov=planner.reserve --cov-fail-under=86 planner

# Runtime stage: the sleepypid daemon. Exposes Prometheus metrics on 9110.
FROM base AS runtime
COPY sleepypid/sleepypid.py ./sleepypid/
EXPOSE 9110
ENTRYPOINT ["python", "sleepypid/sleepypid.py"]
