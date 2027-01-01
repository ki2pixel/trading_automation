FROM python:3.11-slim

# Avoid writing .pyc files
ENV PYTHONDONTWRITEBYTECODE=1
# Force stdout/stderr streams to be unbuffered
ENV PYTHONUNBUFFERED=1
# Set PYTHONPATH so backtest_engine can be imported correctly
ENV PYTHONPATH=/app

WORKDIR /app

# Install system dependencies (e.g. curl for health check, sqlcipher and compilation tools)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    build-essential \
    sqlcipher \
    libsqlcipher-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy dependencies first to leverage caching
COPY requirements-base.txt .
COPY requirements-live.txt .

# Install dependencies
RUN pip install --no-cache-dir -r requirements-live.txt

# Copy source directories and the runner
COPY backtest_engine/ /app/backtest_engine/
COPY configs/ /app/configs/
COPY pine_scripts_convert_to_python/ /app/pine_scripts_convert_to_python/
COPY run_ingestor.py .
COPY run_paper_trader.py .

# Ensure all files are readable and directories executable by any user
RUN chmod -R 755 /app

# Create cache directory and run as a non-root user
RUN mkdir -p /app/cache \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app

USER appuser

# Default environment variables
ENV MALLOC_ARENA_MAX=2
ENV MALLOC_MMAP_THRESHOLD_=131072
ENV PAPER_TRADER_EVAL_WORKERS=1
ENV T212_PRICE_CACHE_PATH=/app/cache/t212_prices.json
ENV PORT=8080
ENV T212_INGESTOR_MODE=worker
ENV T212_BOOTSTRAP=false
ENV T212_POLLING_INTERVAL=60

EXPOSE 8080

# Run the entrypoint script
CMD ["python", "run_ingestor.py"]
