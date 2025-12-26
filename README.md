## api-doc2md – Document → Markdown API
![api-doc2md logo](favicon.ico)

**An example project I have done at work:** Minimal FastAPI service that accepts a document upload, hands it off to Celery workers, and returns Markdown once conversion finishes. The API talks to three converters (docling-modal, docling-local, Mistral) and enforces per-model rate limits so Modal, GPUs, or SaaS APIs do not get overloaded.

---

### Quick Start
- There is no quick start for setting it up from scratch. Do take the time to read this file. 
- However, if it is already up and ready for running, you can use the update_all_nodes.sh script to spin it all up (see below).
- Recommended for real use: Docker Compose stacks below (Redis, API, workers, shared storage all wired).

---

### Architecture At A Glance
```
Client → FastAPI (/jobs) → shared storage (/mnt/apidoc2md by default)
                      ↘ Celery task (Redis broker) ↘ converter backend
```
- API node keeps a lean dependency set and never runs conversions locally, though it also hosts the modal and mistral remote workers.
- Workers mount the same shared directory and pick the right converter.
- Default routing prefers `docling-local`; if local workers are full it auto-routes to `docling-modal`. Pass `model=docling-modal` or `model=mistral` to force a specific backend.
- Modal auto-serve: the API starts `modal serve modal_docling_api.py` on the first docling-modal request, waits for readiness (Modal “app … is stopped” responses are treated as not ready), and sends SIGTERM after ~15 minutes idle.
- Reference topology: 1 API server on a light-weight VM and 3 GPU workers; replace with your own hostnames.

---

### Requirements & Prereqs
- Python 3.12+, pip, POSIX-like host.
- Docker 24+ with Compose plugin.
- Shared filesystem path available to API and workers (`SHARED_STORAGE_PATH`, `/mnt/apidoc2md` by default, use NFS on multiple machines).
- GPU/ROCm stack for docling-local, or a Modal account + CLI/auth on the API host for docling-modal.
- `MISTRAL_API_KEY` if you plan to call the Mistral model (also used as fallback for PDFs Docling cannot handle).
- Optional vision-language descriptions via OpenRouter: set `OPENROUTER_API_KEY` (and optionally `OPENROUTER_VLM_MODEL`, `OPENROUTER_REFERER`, `OPENROUTER_TITLE`). Default model is `google/gemini-3-flash-preview`.
- Network connectivity from workers to the main host on TCP `6379` (Redis).
- Optional worker prep: create cache dirs (`sudo mkdir -p cache/{torch,miopen} && sudo chmod 777 cache cache/*`), set ROCm perflevel high (`sudo rocm-smi --setperflevel high`), disable Wayland if you need headless Rustdesk access (uncomment `WaylandEnable=false` in `/etc/gdm/custom.conf`), install SSH and distribute keys for the update script (`ssh-keygen` + `ssh-copy-id <user@host>`).
- The ROCm dir that is mounted into the local worker containers is `/opt/rocm`. Make sure it exists and has content on any new worker computers. It might be necessary to create a symlink from e.g. `/opt/rocm-7.1.1` to `/opt/rocm` for the content to be there. It varies how it ends up. If there is no content in the rocm dir, you will get a "missing rocm_x64.so" error.

---

### Shared Storage (NFS example)
All components must see the same shared filesystem (e.g., NFS mounted as `/shared` inside containers; default `/mnt/apidoc2md`).
This area might need to be cleaned manually from time to time (`sudo rm -rf *` **inside the `/mnt/apidoc2md` folder** ), though there is a cron job running cleaning all folders older than 30 minutes.

NFS server script (run as root on the host exporting storage):
```bash
#!/usr/bin/env bash
set -e
SHARE_DIR="/mnt/apidoc2md"
SUBNET_CIDR=" 100.100.0.0/16" # change if needed
apt update -y && apt install -y nfs-kernel-server
mkdir -p "$SHARE_DIR" && chmod 777 "$SHARE_DIR"
EXPORTS_LINE="$SHARE_DIR $SUBNET_CIDR(rw,sync,no_subtree_check,no_root_squash)"
grep -q "^$SHARE_DIR " /etc/exports || echo "$EXPORTS_LINE" >> /etc/exports
exportfs -ra && systemctl enable --now nfs-kernel-server
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow from "$SUBNET_CIDR" to any port nfs || true
fi
```

NFS client script (run as root on every worker):
```bash
#!/usr/bin/env bash
set -e
SERVER_IP="api-node.example.internal" # change to your NFS server
SHARE_DIR="/mnt/apidoc2md"
MOUNT_POINT="/mnt/apidoc2md"
apt update -y && apt install -y nfs-common
mkdir -p "$MOUNT_POINT"
mount -t nfs "${SERVER_IP}:${SHARE_DIR}" "$MOUNT_POINT"
FSTAB_LINE="${SERVER_IP}:${SHARE_DIR} ${MOUNT_POINT} nfs defaults,_netdev,x-systemd.automount 0 0"
grep -q "${SERVER_IP}:${SHARE_DIR} " /etc/fstab || echo "$FSTAB_LINE" >> /etc/fstab
mount | grep " ${MOUNT_POINT} " || echo "Warning: mount not visible in 'mount' output."
```

---

### Shared Storage Cleanup (cron)
Keep the shared NFS path on the API host tidy so abandoned jobs do not fill the volume.

1. Install a cleanup helper (adjust `ROOT` if `SHARED_HOST_PATH` differs):
```bash
sudo tee /usr/local/bin/apidoc2md-cleanup.sh >/dev/null <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

ROOT="/mnt/apidoc2md"
STATS_DIR="$ROOT/stats_apidoc2md"

# Delete directories older than 30 minutes except stats_dir
find "$ROOT" -mindepth 1 -maxdepth 1 \
    -path "$STATS_DIR" -prune \
    -o -type d -mmin +30 -print0 | xargs -0 rm -rf
EOF
sudo chmod +x /usr/local/bin/apidoc2md-cleanup.sh
```

2. Add a cron entry on the API server (`sudo crontab -e` as root) to purge every 15 minutes and log to `/var/log/apidoc2md-cleanup.log`:
```
*/15 * * * * /usr/local/bin/apidoc2md-cleanup.sh >> /var/log/apidoc2md-cleanup.log 2>&1
```

---

### update_all_nodes.sh helper
Run updates across API/worker hosts via SSH. Defaults to `git pull`, `docker compose build`, then `up -d` on all hosts. Preferred update method, as it auto substitutes the correct pytorch/rocm build for the workers depending on the installed version on each node.

Usage:
```bash
./update_all_nodes.sh [--no-cache] [--up] [--down-first] [--down] [--nodes worker1,worker2|api-node|...]
```
- `--nodes` comma-separated hosts to touch (default: api + all workers).
- `--no-cache` build without cache.
- `--up` only run `docker compose up -d` (skip build).
- `--down-first` run `docker compose down` (with prune) before build/up.
- `--down` only run `docker compose down` (no build/up).
- `--reset-everything` down with volumes, prune containers/images, and wipe shared storage on the API host (keeps `stats_apidoc2md`, to reset just delete the folder - or individual files - in the NFS area).
- Enter a worker node to inspect the celery queue: `celery inspect active reserved`.


---

### Deployment With Docker Compose
- `docker-compose.main.yml` → Redis + API on the control host.
- `docker-compose.worker.yml` → Celery workers on GPU hosts; point `CELERY_BROKER_URL` at the main Redis instance and mount the same shared storage. Separate worker services target docling-local queues (`--concurrency=4`).

Main host:
```bash
docker compose -f docker-compose.main.yml up -d --build
```
- Redis 7 on `localhost:6379`.
- FastAPI on `localhost:8000` running `python api.py`.
- Compose builds the API image from `python:3.12-slim` (override with `PYTHON_BASE=<image>`).
- Inline response safeguards (`WAIT_*`, `INLINE_RESULT_MAX_BYTES`) ship with hour-long defaults.

Worker hosts:
```bash
docker compose -f docker-compose.worker.yml up -d --build
```
- Builds from `${PYTORCH_BASE:-rocm/pytorch}` with the installed version of ROCm (code detects 7.1 and 7.1.1), and with `INSTALL_MODE=worker` so Docling/Mistral deps are present.
- Uses `network_mode: host` and binds `/dev/kfd`, `/dev/dri`, and `/opt/rocm`; ensure those devices exist and users belong to `video`.
- Set `PYTORCH_BASE` for specific ROCm runtimes; on NVIDIA or CPU-only hosts, swap the base image and remove ROCm device mounts.

---

### Healthcheck .env entries
- Each host running `healthcheck_ping.py` needs its hostname mapped to a healthcheck URL in its local `.env`.
- Supported vars: `DOC2MD` (API host), `NODE1`/`NODE2`/`NODE3` (worker1/2/3), `MODAL` (hosts or containers prefixed modal/celery_worker_modal), and `MISTRAL` (hosts or containers prefixed mistral/celery_worker_mistral).
- On every worker/API node, create `.env` alongside `healthcheck_ping.py` with the correct URL(s); the script auto-picks based on hostname. If the container hostname is generic (e.g., `api`, `74eab7c...`), set `NODE_NAME` in the container to force the mapping.
- If a node lacks a matching env var, the ping will log an error and exit non-zero.

---

### API Usage
- Base URL: `http://localhost:8000`
- Endpoints: `GET /health`, `GET /stats`, `GET /models`, `POST /jobs` (multipart upload, blocks until done), `GET /docs` (Swagger UI).
- `/jobs` returns `{ "markdown": "...", "pages": 4, "model_used": "...", "metadata": {...} }`. If the markdown exceeds `INLINE_RESULT_MAX_BYTES`, fetch it directly from shared storage.
- Optional query params on `/jobs`:
  - `ocr_bitmaps=true|false` (default `false`) to enable/disable Tesseract OCR on bitmap-heavy pages
  - `bitmap_threshold` (default `0.03` when omitted) as the fraction of a page treated as bitmap-heavy; chosen after a visual scan where charts were as small as ~3% of a page (none below that)
  - `cap_pages_at` to limit converted pages
  - `use_vlm=true|false` (default `false`) to call an OpenRouter VLM for picture descriptions (docling-local and docling-modal). The prompt (which can be found in settings.py) is to only return markdown if the image is a chart or diagram. Thus in theory it should be possible to have both vlm and ocr turned on at the same time without too much repetition (though some is inevitable).
  - `vlm_model` to override the VLM (default `google/gemini-3-flash-preview` when `use_vlm=true`). Any vision capable model on openrouter.com can be used. The code can also be adapted to use a local endpoint instead, such as ollama, to run for instance gemma3:27b. But that would mean adding ollama to the container and pulling the model. Would also only work for the local nodes (unless the chosen model fits into the modal VRAM).
  - `system_prompt` to override the default VLM instructions (default prompt asks to tabularize charts/diagrams and otherwise return nothing)
  - `wait_timeout`/`poll_interval` for synchronous wait behavior

Examples:
```bash
curl http://localhost:8000/health
curl http://localhost:8000/models | jq
curl -X POST "http://localhost:8000/jobs?model=docling-local" -F "file=@./sample.pdf"
```

Timeout control (capped server-side):
```bash
curl -X POST "http://localhost:8000/jobs?model=docling-local&wait_timeout=1800&poll_interval=5" \
  -F "file=@./sample.pdf"
```
- Errors: 400 invalid upload, 404 missing job dir, 413 inline result too large, 500 conversion failed, 504 wait timeout.
- Configure `WAIT_MAX_TIMEOUT_SECONDS`, `WAIT_MAX_CONCURRENT_REQUESTS`, and `INLINE_RESULT_MAX_BYTES` via environment variables to match your capacity.

---

### Client Guidance
- Poll `/health` periodically to learn current `model_capacity` (counts per queue) and adjust pressure accordingly.
- Keep a separate client-side queue per model and do not dispatch more concurrent jobs than the capacities reported in `/health`.
- Set `wait_timeout` on `/jobs` requests to match your client-side timeout so both sides agree on when to give up.
- The client picks the model explicitly (`model=docling-local`/`docling-modal`/`mistral`); the API does not auto-switch based on file size or page count.

---

### Known Gaps
- `include_images` is present in some code paths but not implemented by the converters, so image embedding is not supported.

---

### Models
| Model | How to invoke | When to use | Notes |
|-------|---------------|-------------|-------|
| docling-local | default preference when `model` omitted; force with `model=docling-local` | Private corp data, environments with local GPUs | Requires ROCm-compatible GPUs on worker hosts. Rate limited to 12 concurrent jobs by default. |
| docling-modal | auto-selected when local queue is full or force with `model=docling-modal` | Fast conversions, GPU-backed Modal deployment | API auto-starts `modal serve modal_docling_api.py`, polls readiness, and shuts down after ~15 minutes idle. Independently rate limited to 20 concurrent jobs; tune via `DOCLING_MODAL_*`. |
| mistral | `model=mistral` | OCR-friendly layouts, 50 MB max files | Needs `MISTRAL_API_KEY`. Files over 50 MB automatically fall back to docling-local. |
| Picture descriptions | `use_vlm=true` (optional) | Add VLM-based descriptions of charts/diagrams | Uses OpenRouter with `google/gemini-3-flash-preview` by default; set `vlm_model` to override. System prompt (configurable) tells the VLM to tabularize charts/diagrams and return nothing for other images. |

Model quotas are enforced via `src/core/rate_limiter.py` with limits in `src/config/settings.py`. For high scale, adjust:
- `WORKERS` in `settings.py` (max concurrent HTTP requests API can handle).
- `--concurrency` in `docker-compose.worker.yml` (workers per node).

---

### Modal Auto-Serve Behavior
- On the first docling-modal task, the API launches `modal serve modal_docling_api.py` and polls `DOCLING_MODAL_STATUS_ENDPOINT` until it returns HTTP 200, then dispatches the Celery job. If it doesn’t come up before `DOCLING_MODAL_WAIT_TIMEOUT_SECONDS`, the request fails with 503.
- Defaults: wait up to 30 s (`DOCLING_MODAL_WAIT_TIMEOUT_SECONDS`), 1 s poll interval, terminate after 15 m idle (`DOCLING_MODAL_IDLE_SHUTDOWN_SECONDS`).
- Requires the `modal` CLI and credentials on the API host. If the `docling` profile is missing, it will install it using `.env` values: `DOCLING_MODAL_TOKEN_ID`, `DOCLING_MODAL_TOKEN_SECRET`. Please store them in the `.env` file on the main API host.
- You can keep it hot manually by running `modal serve`; the API will reuse the live service.

---

### Smoke Test
After both stacks are running and a worker has registered:
```bash
curl -X POST -F "file=@./sample.pdf" http://localhost:8000/jobs
```
Expect: `{"markdown":"...","pages":5,"model_used":"docling-modal","metadata":{...}}` (use `?model=docling-modal` or `?model=mistral` to target specific backends).

---

### Troubleshooting
- Workers pending: verify Redis is reachable from worker hosts and `CELERY_BROKER_URL` points at the right IP/hostname.
- Jobs fail with “input missing”: shared storage is mis-mounted; confirm API and workers see the same files under `/shared/<job-id>`.
- No GPU detected: ensure `/dev/kfd` and `/dev/dri` exist, ROCm drivers are installed, and container users are in `video`. Set `ROCM_VISIBLE_DEVICES` if needed.
- Large files stuck: align `WAIT_*` and `INLINE_RESULT_MAX_BYTES` (currently 50MB markdown).

---

### Monitoring
First SSH into the nodes, then:
- Use tools like nvtop on the local nodes to inspect GPU utilization
- Glances is another tool to give an overviev of the entire node (containers, mem, disk and network I/O etc.)
- Follow the  logs, e.g. `docker logs <container_name> -f`.
- Inspect installed crontabs (and their logs): `crontab -l`.
- Inspect workload on the API server (mem/disk/CPU): `htop`.

---

### Security Notes
- Redis is host-only in these examples; if you move it elsewhere, protect with firewalls/TLS/ACLs.
- Shared storage contains uploaded documents in plaintext; secure the NFS/Samba export appropriately.
- With host networking, workers inherit the host network namespace; keep OS firewalls up-to-date and restrict who can run containers on production GPU nodes.

---

### ROCm Quick Check (Optional)
Confirm ROCm and PyTorch visibility on a host:
```bash
alias drun='sudo docker run -it --network=host --device=/dev/kfd --device=/dev/dri --group-add=video --ipc=host --cap-add=SYS_PTRACE --security-opt seccomp=unconfined --shm-size 16G -v $HOME/dockerx:/dockerx -w /dockerx'
drun rocm/pytorch:latest
```
Inside the container:
```python
python -c "import torch; print(torch.__version__); print(torch.version.hip)"
```

---
### A note on upgrading ROCm
The only supported method is to completely uninstall the previous version and install the new. This can be messy, so it might not be worth it for minor updates. Easiest seems to be to reinstall Ubuntu to start from scratch.

The ROCm version on the worker host needs to match the base image used for the Docker container. Find the matching base image here: https://hub.docker.com/r/rocm/pytorch/tags.
ROCm 7.1 vastly outperforms 7.1.1, the prior utilizes the GPU to 100%, the latter to 75% on average.


### Tools & Samples
- `example_client.py` – simple client.
