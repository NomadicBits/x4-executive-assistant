# X4 Executive Assistant: Design Review and Implementation Plan (Work in Progress)

This document contains the consolidated record of the architecture and implementation plan for the X4 voice-controlled AI assistant. 

---

## 1. System Architecture & Topology

The topology divides responsibilities between the **Gaming PC (Bazzite Host)** and the **DGX Spark (Headless AI Server)**.

```mermaid
graph TD
    subgraph Gaming PC (Bazzite Host - GPU Enabled)
        X4[X4: Foundations] <-->|LuaSocket Port 9000| MCP[x4_mcp_server.py: FastMCP :8765]
        Ody[Odysseus Container: Port 7000] <-->|Localhost MCP| MCP
        OdyUI[Odysseus Web Panel] <-->|API / Web Panel| Ody
        PTT[x4_ptt_helper.py] -->|/dev/input evdev| X4Input[Physical Key F13 / HOTAS]
        PTT -->|Whisper STT / API| Ody
        PTT -->|TTS Playback| Audio[PipeWire / speakers]
    end

    subgraph DGX Spark (Headless AI Server)
        HAProxy[HAProxy: Port 80 / 443] -->|vllm backend| vLLM[vLLM Container: Port 8000]
        vLLM <-->|Qwen3.5-122B-A10B| GPUs[NVIDIA Grace Blackwell GPUs]
    end

    Ody <-->|HTTPS LAN /v1| HAProxy
```

---

## 2. File Inventory & Current Status

| File Name | Location | Purpose | Status |
| :--- | :--- | :--- | :--- |
| [x4_voice_agent_design.md](../../x4_voice_agent_design.md) | Root | System blueprint and design logs. | **Complete** |
| [agent.md](../../agent.md) | Root | Instructions loaded by the Odysseus agent defining behavior and safety rules. | **Complete** |
| [x4_mcp_server.py](../../x4_mcp_server.py) | Root | FastMCP server exposing reading, action, and modding tools to Odysseus. | **Active** (Socket Client Implemented) |
| [x4_ptt_helper.py](../../x4_ptt_helper.py) | Root | Global hotkey controller for capturing mic input when X4 has full-screen focus. | **Stub** (requires configuration values) |
| [routes_voice.py](../../routes_voice.py) | Root | FastApi Router providing the TTS endpoint (using Piper CPU or proxy URL). | **Complete** (needs integration into Odysseus backend) |
| [voice_panel.js](../../voice_panel.js) | Root | Browser push-to-talk panel that listens to F9 and reads chat replies aloud. | **Complete** (needs integration into Odysseus frontend) |

---

## 3. Gaming PC (Bazzite Host) Configuration

Bazzite is an immutable, gaming-focused OS. We leverage containers and native packages to run the client-side stack.

### A. GPU Support on Bazzite
Bazzite natively supports NVIDIA, AMD, and Intel GPUs.
*   **Odysseus Container Integration**: The Odysseus Docker Compose file can be configured to use the host's GPU resources for hardware-accelerated STT/TTS (e.g., using `faster-whisper` on GPU with CUDA, or Piper with GPU runtimes) if desired, although running them on CPU is highly efficient and leaves the GPU fully available for *X4: Foundations*.
*   To enable NVIDIA GPU support in Odysseus container, ensure the NVIDIA Container Toolkit is active and configure the `deploy` section in `docker-compose.yml`:
    ```yaml
    services:
      odysseus:
        # ... other config ...
        deploy:
          resources:
            reservations:
              devices:
                - driver: nvidia
                  count: all
                  capabilities: [gpu]
    ```

### B. Odysseus Deployment (Docker Compose)
Instead of running Odysseus natively in a python virtual environment, deploy it inside a container using the Docker Compose file provided in its repository:
1.  Clone the Odysseus repository on the Bazzite host:
    ```bash
    git clone https://github.com/pewdiepie-archdaemon/odysseus.git ~/odysseus
    cd ~/odysseus
    ```
2.  Inject the custom voice panels and backend router:
    *   Copy [routes_voice.py](../../routes_voice.py) into `~/odysseus/routes/voice.py`.
    *   Edit `~/odysseus/app.py` to import and register the voice router (`app.include_router(voice_router)`).
    *   Copy [voice_panel.js](../../voice_panel.js) into `~/odysseus/static/js/voice_panel.js`.
    *   Edit `~/odysseus/static/index.html` to add `<script src="/static/js/voice_panel.js" defer></script>`.
3.  Build and run the container:
    ```bash
    docker compose up -d --build
    ```

---

## 4. DGX Spark Setup & Model Deployment Plan

The DGX Spark serves the high-parameter model `Qwen3.5-122B-A10B` using `vLLM` in a container, routing incoming requests through HAProxy.

### A. Step-by-Step Model Setup & Launch
1.  **Pull the vLLM Container Image**:
    On the DGX Spark, fetch the latest CUDA-optimized vLLM image:
    ```bash
    podman pull docker.io/vllm/vllm-openai:latest
    ```
2.  **Download the Model**:
    Download `nvidia/Qwen3.5-122B-A10B-NVFP4` (ModelOpt FP4 quantized version for optimal execution speed and Blackwell hardware acceleration):
    ```bash
    pip install huggingface_hub
    huggingface-cli download nvidia/Qwen3.5-122B-A10B-NVFP4 --local-dir /model_cache/Qwen3.5-122B-A10B-NVFP4
    ```
3.  **Run the vLLM Container**:
    Start the container mapping port `8000` and allocating the GPU with the proper OCI annotations, environment variables, and driver capabilities:
    ```bash
    podman run -d --name vllm-server \
      -e NVIDIA_VISIBLE_DEVICES=all \
      -e NVIDIA_DRIVER_CAPABILITIES=all \
      -e VLLM_NVFP4_GEMM_BACKEND=marlin \
      -e HF_TOKEN="$(cat ~/hf-token)" \
      --annotation run.ocispec.org/gpu=all \
      --device nvidia.com/gpu=all \
      --security-opt=label=disable \
      -v /model_cache:/model_cache \
      -p 127.0.0.1:8000:8000 \
      --ipc=host \
      nvcr.io/nvidia/vllm:26.04-py3 \
      --model /model_cache/Qwen3.5-122B-A10B-NVFP4 \
      --quantization modelopt_fp4 \
      --kv-cache-dtype fp8 \
      --max-model-len 32768 \
      --trust-remote-code \
      --reasoning-parser qwen3 \
      --tool-call-parser qwen3_coder \
      --enable-auto-tool-choice
    ```

### B. HAProxy Configuration & Routing
HAProxy acts as a reverse proxy on the DGX Spark, listening on port `80` (HTTP) and `443` (HTTPS) with SSL terminated using the local certificate `/etc/haproxy/certs/vllm.example.internal.pem`.

*   **Active Routing**: Routes any request starting with `/v1` to the `vllm-server` backend listening on `127.0.0.1:8000`.
*   **Unused Configurations**: All configurations related to `openwebui` have been commented out to keep the system minimal and secure.

The active `/etc/haproxy/haproxy.cfg` rules:
```haproxy
frontend http-in
    bind *:80
    mode http
    # Redirect to HTTPS unless it's a request to vLLM's /v1
    redirect scheme https if !{ ssl_fc } !{ path_beg /v1 }
    use_backend vllm if { path_beg /v1 }

frontend https-in
    bind *:443 ssl crt /etc/haproxy/certs/vllm.example.internal.pem
    mode http
    option forwardfor
    http-request set-header X-Forwarded-Proto https
    use_backend vllm if { path_beg /v1 }
    # default_backend openwebui

# backend openwebui
#     mode http
#     # Optimized for Open WebUI Real-time Streaming
#     timeout tunnel 1h
#     http-request set-header X-Forwarded-Host %[req.hdr(Host)]
#     http-request set-header X-Forwarded-Port %[dst_port]
#     server openwebui-server 127.0.0.1:8080 check

backend vllm
    mode http
    # Optimized for LLM Streaming
    timeout tunnel 1h
    http-request set-header X-Forwarded-Host %[req.hdr(Host)]
    http-request set-header X-Forwarded-Port %[dst_port]
    server vllm-server 127.0.0.1:8000 check
```

---

## 5. Validation Checks for the DGX Spark

Perform these validation tests on the DGX Spark to guarantee the model and proxy are operating correctly.

### Check 1: Verify the vLLM Container Status
Ensure the container is running and not restarting:
```bash
docker ps -f name=vllm-server
```
*Expected Output*: Status shows `Up X hours` (no frequent restarts).

### Check 2: Inspect Container Boot Logs
Verify the model has loaded successfully into the GPU memory and the server is listening:
```bash
docker logs vllm-server | grep -E "Application startup complete|Uvicorn running"
```
*Expected Output*: Output confirming that the API server is up and listening on `http://0.0.0.0:8000`.

### Check 3: Check Local Port Listener
Verify that port `8000` is being listened to locally on the host loopback:
```bash
ss -tulnp | grep 8000
```
*Expected Output*: A line showing a `LISTEN` state on `127.0.0.1:8000` owned by docker/containerd.

### Check 4: Query the Model Directly via Localhost
Send a standard chat completion request to the local vLLM API:
```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "/model_cache/Qwen3.5-122B-A10B-NVFP4",
    "messages": [{"role": "user", "content": "Hello, co-pilot."}],
    "max_tokens": 10
  }'
```
*Expected Output*: A JSON response containing a generated text response (e.g. `"Hello! How can I assist you in your flight today?"`).

### Check 5: Query the Model Externally through HAProxy (HTTPS)
Verify that HAProxy is forwarding requests properly from external networks:
```bash
curl -k https://vllm.example.internal/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "/model_cache/Qwen3.5-122B-A10B-NVFP4",
    "messages": [{"role": "user", "content": "Ping"}],
    "max_tokens": 5
  }'
```
*Expected Output*: The same structure of chat completion JSON response, confirming HAProxy routes SSL requests to the backend vLLM container correctly.

### Check 6: Check GPU Utilization
Ensure the model is actually utilizing the GPUs:
```bash
nvidia-smi
```
*Expected Output*: Under the processes section, you should see the `python3` process running vLLM consuming video memory across the allocated GPUs.
