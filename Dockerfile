# Runtime image for the API and worker
ARG PYTHON_BASE=python:3.12-slim
FROM ${PYTHON_BASE}

# INSTALL_MODE controls dependency footprint:
# - api (default): minimal API deps
# - worker_local: full stack (docling/pytorch)
# - worker_modal: lightweight deps for modal queue
# - worker_mistral: lightweight deps for mistral queue
ARG INSTALL_MODE=api

ENV PYTHONUNBUFFERED=1
WORKDIR /app

# Install build deps for optional native wheels (add common libs needed by many
# scientific and imaging Python packages). If you have a very small surface you
# can trim these later.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       build-essential \
       gcc \
       libffi-dev \
       python3-dev \
       libsm6 \
       libxrender1 \
       libxext6 \
       libjpeg-dev \
       libpng-dev \
       libopenblas-dev \
       git \
       openssh-client \
       curl \
       ca-certificates \
       procps \
       cron \
    && rm -rf /var/lib/apt/lists/*

# --- Install Tesseract only for worker modes ---
ARG INSTALL_MODE
ENV INSTALL_MODE=${INSTALL_MODE}

RUN case "$INSTALL_MODE" in \
        worker|worker_local|worker_modal) \
            apt-get update && \
            apt-get install -y --no-install-recommends \
                tesseract-ocr \
                tesseract-ocr-swe \
                tesseract-ocr-eng \
                tesseract-ocr-nor \
                tesseract-ocr-dan \
                tesseract-ocr-fin \
                tesseract-ocr-fra \
                tesseract-ocr-deu \
                tesseract-ocr-isl \
                tesseract-ocr-lit \
                tesseract-ocr-est \
                tesseract-ocr-nld \
                tesseract-ocr-chi-sim \
                tesseract-ocr-lav \
                tesseract-ocr-spa \
                tesseract-ocr-por \
                tesseract-ocr-ita \
                tesseract-ocr-jpn \
                tesseract-ocr-kor \
                tesseract-ocr-msa \
                tesseract-ocr-ind \
                tesseract-ocr-tha \
                tesseract-ocr-heb \
                tesseract-ocr-rus \
                tesseract-ocr-pol \
                tesseract-ocr-ara \
                tesseract-ocr-tur \
                tesseract-ocr-ces \
                tesseract-ocr-hun \
                tesseract-ocr-slk \
                tesseract-ocr-slv \
                tesseract-ocr-vie \
                tesseract-ocr-hin \
                tesseract-ocr-ell \
                tesseract-ocr-ron \
                tesseract-ocr-bul \
                libtesseract-dev \
                libleptonica-dev \
                pkg-config && \
            echo "Setting TESSDATA_PREFIX to /usr/share/tesseract-ocr/5/tessdata" && \
            echo "export TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata" >> /etc/profile.d/tesseract.sh && \
            rm -rf /var/lib/apt/lists/*; \
        ;; \
        *) \
            echo "Skipping Tesseract installation (INSTALL_MODE=$INSTALL_MODE)"; \
        ;; \
    esac

ENV TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata

# Copy dependency manifests
COPY requirements.api.txt /tmp/requirements.api.txt
COPY requirements.worker.modal.txt /tmp/requirements.worker.modal.txt
COPY requirements.worker.mistral.txt /tmp/requirements.worker.mistral.txt

# Install dependencies based on target mode (cached unless requirements change).
RUN pip install --root-user-action=ignore --upgrade pip setuptools wheel \
    && if [ "${INSTALL_MODE}" = "api" ]; then \
         pip install --root-user-action=ignore -r /tmp/requirements.api.txt; \
       elif [ "${INSTALL_MODE}" = "worker_modal" ]; then \
         pip install --root-user-action=ignore -r /tmp/requirements.worker.modal.txt; \
       elif [ "${INSTALL_MODE}" = "worker_mistral" ]; then \
         pip install --root-user-action=ignore -r /tmp/requirements.worker.mistral.txt; \
       else \
         pip install --root-user-action=ignore -r /tmp/requirements.worker.modal.txt; \
       fi

# Copy the rest of the repository
COPY . /app

# Install the project (no deps for known modes to keep cache hits high)
RUN if [ "${INSTALL_MODE}" = "api" ]; then \
         pip install --root-user-action=ignore --no-deps .; \
       elif [ "${INSTALL_MODE}" = "worker_modal" ]; then \
         pip install --root-user-action=ignore --no-deps .; \
       elif [ "${INSTALL_MODE}" = "worker_mistral" ]; then \
         pip install --root-user-action=ignore --no-deps .; \
       else \
         # worker_local (or default fallback) pulls full dependency stack
         pip install --root-user-action=ignore .; \
       fi

# Install the static crontab (healthcheck_ping.py reads .env via python-dotenv).
RUN if [ -f /app/crontab ]; then \
        crontab /app/crontab; \
    else \
        echo "No crontab file found at /app/crontab; skipping cron installation."; \
    fi
# Start cron in the background before running the container command.
ENTRYPOINT ["/bin/bash", "-lc", "cron && exec \"$@\"", "bash"]

# Shared mount inside the container
VOLUME ["/shared"]

EXPOSE 8000

# Default command: start the API (can be overridden by docker-compose commands)
CMD ["python", "api.py"]
