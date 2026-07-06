# 观测系统服务清单

> 最后更新: 2026-07-06
> 主机: xuefeiz2-server (Ubuntu Linux, NVIDIA RTX PRO 6000 Blackwell)

## 服务总览

| 服务 | 端口 | 协议 | 运行方式 | 配置文件 |
|------|------|------|----------|----------|
| vLLM | 9070 | HTTP | 直接进程 | `/home/xuefeiz2/deploy/vllm-prod/` |
| LiteLLM Proxy | 15721 | HTTP | 直接进程 | `/home/xuefeiz2/deploy/proxy-switch/litellm-proxy-config.yaml` |
| NVIDIA Exporter | 9400 | HTTP | systemd service | `/usr/local/bin/nvidia-prometheus-exporter.py` |
| Prometheus | 9091 | HTTP | Docker | `/home/xuefeiz2/deploy/vllm-grafana/prometheus.yaml` |
| Grafana | 3000 | HTTP | Docker | `/home/xuefeiz2/deploy/vllm-grafana/provisioning/` |

## 数据流

```
┌──────────┐    HTTP     ┌────────────┐    HTTP    ┌───────┐
│  Agent   │ ──────────> │  LiteLLM   │ ─────────> │  vLLM │
│ (客户端) │  :15721     │   Proxy    │  :9070     │ Server│
└──────────┘             └────────────┘             └───────┘
                               │                         │
                              /metrics/                /metrics
                               │                         │
                         ┌─────┴────────────────────────┴───────┐
                         │       Prometheus (每 5s pull)         │
                         │         :9091/api/v1/query            │
                         └───────────────────────┬───────────────┘
                                                 │
                                          /metrics (GPU)
                                                 │
                                       ┌─────────┴───────┐
                                       │ NVIDIA Exporter │
                                       │ systemd service │
                                       └─────────────────┘
                                                 │
                                          Grafana (:3000)
                                          可视化 Dashboard
```

## 服务详情

### vLLM Server

- **端口**: 9070
- **指标端点**: `/metrics` (无认证)
- **模型**: Qwen3.6-27B-FP8 (FP8 量化)
- **配置**: 70% GPU 显存, 8 max-sequences, 前缀缓存启用
- **主要指标**:
  - `vllm:num_requests_running` - 当前运行中的请求数
  - `vllm:num_requests_waiting` - 排队中的请求数
  - `vllm:kv_cache_usage_perc` - KV cache 使用率 (0-1)
  - `vllm:prefix_cache_hits_total` - 前缀缓存命中数
  - `vllm:prefix_cache_queries_total` - 前缀缓存查询数
  - `vllm:e2e_request_latency_seconds` - 端到端延迟 (histogram)
  - `vllm:time_to_first_token_seconds` - TTFT (histogram)
  - `vllm:inter_token_latency_seconds` - ITL (histogram)
  - `vllm:generation_tokens_total` - 输出 token 累计数
  - `vllm:prompt_tokens_total` - 输入 token 累计数
  - `vllm:request_prefill_time_seconds` - Prefill 阶段耗时
  - `vllm:request_decode_time_seconds` - Decode 阶段耗时

### LiteLLM Proxy

- **端口**: 15721
- **指标端点**: `/metrics/` (Bearer Token: `sk-litellm-proxy`)
- **功能**: 模型路由, 并发控制 (max_num_seqs=8), 重试
- **主要指标**:
  - `litellm_proxy_total_requests_metric_total` - 总请求数
  - `litellm_proxy_failed_requests_metric_total` - 失败请求数
  - `litellm_request_total_latency_metric` - 总延迟 (histogram)
  - `litellm_in_flight_requests` - 正在处理的请求数
  - `litellm_request_queue_time_seconds` - 排队时间
  - `litellm_input_tokens_metric_total` - 输入 token 数
  - `litellm_output_tokens_metric_total` - 输出 token 数

### NVIDIA GPU Exporter

- **端口**: 9400
- **指标端点**: `/metrics` (无认证)
- **运行方式**: systemd service (`nvidia-prometheus-exporter.service`)
- **脚本路径**: `/usr/local/bin/nvidia-prometheus-exporter.py`
- **原理**: 每被 pull 一次调用 `nvidia-smi` 获取 GPU 状态
- **主要指标**:
  - `nvidia_gpu_utilization` - GPU 利用率 (%)
  - `nvidia_memory_utilization` - 显存利用率 (%)
  - `nvidia_memory_used_bytes` - 已用显存 (bytes)
  - `nvidia_memory_free_bytes` - 剩余显存 (bytes)
  - `nvidia_power_draw_watts` - 实际功耗 (W)
  - `nvidia_power_limit_watts` - 功耗上限 (W)
  - `nvidia_gpu_temperature_celsius` - GPU 温度 (°C)
  - `nvidia_gpu_clocks_mhz` - 核心频率 (MHz)
  - `nvidia_memory_clocks_mhz` - 显存频率 (MHz)
  - `nvidia_gpu_fan_speed` - 风扇转速 (%)

### Prometheus

- **端口**: 9091 (API), 内部存储
- **运行方式**: Docker (`vllm-prometheus`)
- **配置文件**: `/home/xuefeiz2/deploy/vllm-grafana/prometheus.yaml`
- **Scrape 间隔**: 5 秒
- **保留时间**: 默认 15 天
- **数据源**:
  1. `vllm` → `localhost:9070/metrics`
  2. `litellm` → `localhost:15721/metrics/` (Bearer Token 认证)
  3. `nvidia_gpu` → `localhost:9400/metrics`

### Grafana

- **端口**: 3000
- **运行方式**: Docker (`vllm-grafana`)
- **认证**: 用户名 `admin`, 密码 `admin`
- **数据源**: Prometheus (`localhost:9091`)

## Dashboard 清单

| Dashboard | UID | 用途 |
|-----------|-----|------|
| NVIDIA GPU 监控 | `nvidia-gpu-monitoring` | GPU 硬件指标 (利用率/温度/功耗/频率) |
| Token 消耗统计 | `token-consumption` | Token 累计/增量/每日统计 |
| vLLM + LiteLLM 全观测 Dashboard | `vllm-full-monitoring` | 并发/队列/KV cache/延迟/token 统计 |
| Performance Statistics | `performance-statistics` | vLLM 性能 (旧版) |
| Query Statistics_New4 | `query-statistics4` | vLLM 查询统计 (旧版) |
| LiteLLM Prod v2 | `be059pwgrlg5cf` | LiteLLM 代理指标 |
| LLM Proxy | `rgRrHxESz` | LiteLLM 旧版 |

## 启动/重启命令

```bash
# Prometheus + Grafana
cd /home/xuefeiz2/deploy/vllm-grafana
docker compose up -d
docker compose restart prometheus
docker compose restart grafana

# NVIDIA Exporter (systemd)
sudo systemctl restart nvidia-prometheus-exporter
sudo systemctl status nvidia-prometheus-exporter

# LiteLLM (手动启动)
# 查看运行中的进程
ps aux | grep litellm

# vLLM (手动启动)
ps aux | grep vllm
```

## 故障排查

- **Prometheus target down**: `curl http://localhost:9091/api/v1/targets` 查看状态
- **Grafana 空白**: 检查数据源配置, 确认 Prometheus 有数据
- **GPU 指标无数据**: 检查 `curl http://localhost:9400/metrics` 是否有返回
- **Prometheus 无数据**: 检查配置文件中的 target 地址是否正确
- **重启后 NVIDIA Exporter 停止**: `sudo systemctl restart nvidia-prometheus-exporter`
