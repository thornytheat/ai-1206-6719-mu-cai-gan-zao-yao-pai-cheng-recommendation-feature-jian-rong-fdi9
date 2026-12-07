> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 木材干燥窑排程推荐特征兼容与传感断流兜底 (`timber_kiln_feats`)

面向家具板材厂干燥窑排程推荐系统的线上特征版本兼容、Point-in-Time 防标签穿越及温湿探头断流兜底引擎。全工程仅使用 Python 3.11 标准库实现（零第三方依赖），支持 CLI 命令行、标准库 HTTP JSON 服务及 Docker Compose 离线一键部署。

## 核心能力

- **Point-in-Time 防穿越与梯度 DAG 环检 (`lumber_cut_guard`)**：严格按排程基准时刻截断窑内传感器读数与烘干后开裂率标签，拒绝未来事件进入特征向量；采用非递归迭代栈环检测校验衍生含水率梯度依赖图。
- **多代树种特征契约桥接 (`wood_ver_bridge`)**：支持 `v1`（芯表含水率与干湿球温度）→ `v2`（平衡含水率 EMC 与厚度水分梯度）→ `v3`（树种-板厚干燥应力曲线）三代双向/升版兼容转换，并绑定 `config_hash` 缓存失效。
- **流式心理干湿与含水率 Welford 归一 (`humidity_welford`)**：单趟 Welford 在线均值/方差归约与 Chan 批合并，规避大常数偏移抵消误差，提供零方差、空批与全负样本桶除零保护。
- **三级探头断流兜底与热力学 OOD 拒判 (`sensor_out_mux`)**：按 `live_probe -> chamber_peer_probe -> timber_species_baseline` 三级自动降级；基于 Helmholtz 自由能偏差与温度缩放校准拦截物理不可能的异常窑况日志。
- **批不变排程特征帧打包 (`kiln_frame_pack`)**：以显式有效位置掩码隔离多窑区动态 Padding 批次，保证 `batch=1` 与混合长短动态拼批在有效槽位上的输出误差 `< 1e-9`。
- **乐观锁契约库与哈希广播失效 (`wood_feat_vault`)**：基于 SQLite WAL (`BEGIN IMMEDIATE`) 实现单调版本号乐观锁升级与回滚，变更 `config_hash` 后同步失效下游特征桥接、兜底基线与审计归档缓存。
- **特征帧与断流审计归档 (`timber_feat_log`)**：记录每次推理的 `config_hash`、兜底层级计数、OOD 拒判统计与原子化 JSON 导出（含只读路径回退）。
- **已发布探头读数撤回与影响判定 (`probe_recall`)**：从排程特征组装入口撤回单支已发布读数；按窑区血缘区分本区 `live_probe` 的 `RECOMPUTE` 与外区 `chamber_peer_probe` 合成污染的 `SUSPEND`，不搞整窑一刀切；写者优先读写锁保证撤回生效后新帧不再含该读数，`idempotency_key` 保证重试不重复改动，批次快照支持原帧逐位复盘重放。

## 快速开始

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 子命令

```bash
# 运行标准正常窑况与三代契约演示
PYTHONPATH=src python3 -m timber_kiln_feats.cli demo

# 运行含未来标签穿越诱饵、探头离线与物理异常读数的退化场景演示
PYTHONPATH=src python3 -m timber_kiln_feats.cli degraded

# 组装指定样本批次特征帧
PYTHONPATH=src python3 -m timber_kiln_feats.cli assemble --input sample_data/kiln_chamber_telemetry.json

# 升级或回滚树种特征契约版本（需匹配 expected_version）
PYTHONPATH=src python3 -m timber_kiln_feats.cli upgrade --target-version 3 --expected-version 1
PYTHONPATH=src python3 -m timber_kiln_feats.cli rollback --target-version 2 --expected-version 3

# 查看与导出审计日志
PYTHONPATH=src python3 -m timber_kiln_feats.cli logs --limit 10

# 撤回一支已发布探头读数（同 idempotency-key 重试安全，不重复改动排程结果）
PYTHONPATH=src python3 -m timber_kiln_feats.cli recall \
  --kiln-id KILN-BEECH-DEGRADED --zone-id Z1-LIVE-OK --probe-id P-BCH-1 \
  --ts 2026-12-06T08:58:30Z --idempotency-key recall-0001

# 复盘重放某次组装批次（应用当前撤回），并对暂停结果执行重算
PYTHONPATH=src python3 -m timber_kiln_feats.cli replay --batch-id 1
PYTHONPATH=src python3 -m timber_kiln_feats.cli resolve-suspended
```

### 3. 启动 HTTP 服务与 Docker Compose

```bash
# 本地直接启动（默认监听 0.0.0.0:8000，可通过 TKF_PORT 覆盖）
PYTHONPATH=src TKF_PORT=19219 TKF_DB_PATH=/tmp/tkf_local.sqlite3 python3 -m timber_kiln_feats.server

# Docker Compose 一键启动（宿主机映射 19219 -> 容器 8000）
docker compose up --build -d
curl -s http://127.0.0.1:19219/healthz
curl -s http://127.0.0.1:19219/routes
```

## HTTP 接口一览

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 服务健康状态、当前契约版本与 `config_hash` |
| `GET /routes` | 全部可用端点清单与环境变量说明 |
| `POST /api/timber/features` | 接收干燥窑多窑区采样与调度时间，输出防穿越且带基线兜底的打包特征帧 |
| `POST /api/timber/schema/upgrade` | 乐观锁升级树种特征契约版本并广播失效下游缓存 |
| `POST /api/timber/schema/rollback` | 乐观锁回滚至历史稳定契约版本并重算 `config_hash` |
| `GET /api/timber/logs` | 查询最近审计归档记录并支持原子快照导出 |
| `POST /api/timber/probe-recall` | 撤回一支已发布探头读数，判定本区重算 / 外区暂停（幂等） |
| `POST /api/timber/assembly/replay` | 用不可变批次快照重放组装，应用当前撤回得到修正帧 |
| `POST /api/timber/suspended/resolve` | 对全部当前暂停窑区结果剔除撤回读数后重算 |
| `GET /api/timber/suspended` | 列出当前被撤回暂停的窑区结果 |
