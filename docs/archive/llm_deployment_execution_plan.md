# DGX Spark: LLM Model Deployment Execution Plan

This execution plan outlines the steps to deploy the `nvidia/Qwen3.5-122B-A10B-NVFP4` model using `vLLM` on the Grace Blackwell (GB10) GPU of this DGX Spark host (`vllm.example.internal`).

---

## 1. System Context & Resources

*   **Host**: `vllm.example.internal` (Ubuntu 24.04, aarch64)
*   **GPU**: 1x NVIDIA GB10 (Grace Blackwell architecture, Persistence Mode active)
*   **Container Runtime**: Podman with NVIDIA Container Toolkit active (integration verified successfully via `nvidia-smi` inside Podman).
*   **Proxy Routing**: HAProxy terminates SSL at port `443` and redirects all `/v1` requests to port `8000` (`vllm-server` backend).

---

## 2. Option A: Automated Execution (Recommended)

We have created an automated deployment script at [deploy_vllm.sh](../../scripts/setup/deploy_vllm.sh). 

### How to Run:
1.  Navigate to the setup directory:
    ```bash
    cd $REPO_ROOT/scripts/setup
    ```
2.  Make the script executable:
    ```bash
    chmod +x deploy_vllm.sh
    ```
3.  Execute the script:
    ```bash
    ./deploy_vllm.sh
    ```

The script will:
*   Verify Podman GPU integration.
*   Spin up a Python container to safely download the model using parallel `hf_transfer` streams (saving it to `~/model_cache/Qwen3.5-122B-A10B-NVFP4`).
*   Shut down any existing `vllm-server` container.
*   Start the `docker.io/vllm/vllm-openai:latest` container configured with optimal quantization (ModelOpt FP4) and model lengths.
*   Run a loop checking `podman logs` until the model has fully loaded.
*   Test the loopback port and reload `haproxy`.

---

## 3. Option B: Manual Step-by-Step Execution

If you prefer to execute the commands individually:

### Step 1: Initialize Directories
Create the cache directory where the model parameters will be stored persistently:
```bash
mkdir -p ~/model_cache/Qwen3.5-122B-A10B-NVFP4
```

### Step 2: Download the Quantized Model
We run a short-lived Podman container to handle the download using HuggingFace's fast transfer plugin (`hf_transfer`). This avoids having to install local python packaging dependencies:
```bash
podman run --rm \
  -v ~/model_cache/Qwen3.5-122B-A10B-NVFP4:/model \
  -e HF_HUB_ENABLE_HF_TRANSFER=1 \
  docker.io/library/python:3.10-slim \
  bash -c "pip install -q huggingface_hub[hf_transfer] && python3 -c \"
from huggingface_hub import snapshot_download
snapshot_download(
    repo_id='nvidia/Qwen3.5-122B-A10B-NVFP4',
    local_dir='/model',
    local_dir_use_symlinks=False,
    resume_download=True
)
\""
```

### Step 3: Run the vLLM Container
Start the vLLM serving container using the official NVIDIA container and model settings:
```bash
podman run -d \
  --name vllm-server \
  -e NVIDIA_VISIBLE_DEVICES=all \
  -e NVIDIA_DRIVER_CAPABILITIES=all \
  -e VLLM_NVFP4_GEMM_BACKEND=marlin \
  -e HF_TOKEN="$(cat ~/hf-token)" \
  --annotation run.ocispec.org/gpu=all \
  --device nvidia.com/gpu=all \
  --security-opt=label=disable \
  -v ~/model_cache/Qwen3.5-122B-A10B-NVFP4:/model \
  -p 127.0.0.1:8000:8000 \
  --ipc=host \
  nvcr.io/nvidia/vllm:26.04-py3 \
  --model /model \
  --quantization modelopt_fp4 \
  --kv-cache-dtype fp8 \
  --max-model-len 32768 \
  --trust-remote-code \
  --reasoning-parser qwen3 \
  --tool-call-parser qwen3_coder \
  --enable-auto-tool-choice
```

### Step 4: Verify HAProxy and Reload Routing
Ensure HAProxy routing configurations are correct and reload:
```bash
sudo haproxy -c -f /etc/haproxy/haproxy.cfg
sudo systemctl reload haproxy
```

---

## 4. Verification & Validation Checks

Ensure all validation checks pass to declare the system operational:

### 1. GPU Status Check
Verify that the `vllm-server` process is allocating GPU memory:
```bash
nvidia-smi
```
*Expected Result*: Under "Processes", a `python3` command (running vLLM) should be consuming 40GB+ of VRAM on the GB10 GPU.

### 2. Container Startup Status
Check the logs of the server to confirm it has finished loading model tensors:
```bash
podman logs vllm-server 2>&1 | tail -n 20
```
*Expected Result*: Logs should contain lines indicating:
`INFO:     Application startup complete.`
`INFO:     Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)`

### 3. API Query via Localhost Loopback
Submit a curl request directly to port `8000`:
```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "/model",
    "messages": [{"role": "user", "content": "Tell me what ship is the best miner in X4."}],
    "max_tokens": 50
  }'
```
*Expected Result*: A valid JSON response containing model output text recommending an X4 miner (e.g. Magnetar, Wyvern, or Crane).

### 4. API Query via External HTTPS
Verify that HAProxy is cleanly forwarding SSL request parameters from external ports:
```bash
curl -k -s https://vllm.example.internal/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "/model",
    "messages": [{"role": "user", "content": "Ping"}],
    "max_tokens": 10
  }'
```
*Expected Result*: The model returns a text response through HAProxy, confirming connection routing works over HTTPS.

---

## 5. Troubleshooting Guide

*   **Error: Podman run complains about `--gpus all`**:
    
    *Fix*:
    ```bash
    sudo nvidia-container-toolkit-cli configure podman
    sudo systemctl restart podman
    ```
*   **Error: Model server crashes with Out-of-Memory (OOM)**:
    Grace Blackwell GPUs have high memory pools, but the sequence lengths or batch setups might exceed them if other GPU tasks are running.
    *Fix*: Reduce max model length by adding `--max-model-len 16384` or `--gpu-memory-utilization 0.90` parameters during the vLLM container start.
*   **Download fails or stalls**:
    HuggingFace network rates may drop.
    *Fix*: Re-running the script or the download container will automatically resume downloading from where it stalled.
