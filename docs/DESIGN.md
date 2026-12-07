# 木材干燥窑排程推荐特征兼容与传感断流兜底设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐（工业制造排程推荐特征工程）
- 工程定位：面向家具板材厂干燥窑排程推荐链路，提供 Point-in-Time 防穿越校验、多代树种契约转换、流式 Welford 心理干湿统计、三级探头离线兜底与乐观锁配置传播的纯标准库特征处理核心。
- 目标场景：干燥工艺排程工程师与线上推荐特征服务在树种切换、干燥规程升版以及窑区温湿/含水率探头断流场景下，持续生成无未来标签泄露、批结果不变且可溯源的特征帧。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `lumber_cut_guard` | Point-in-Time 未来传感器与开裂标签截断、衍生梯度 DAG 迭代环检 | `CLI assemble` / `POST /api/timber/features` | `src/timber_kiln_feats/lumber_cut_guard/` | `tests/test_lumber_cut_guard.py` |
| `wood_ver_bridge` | `v1 -> v2 -> v3` 树种特征契约桥接与 `config_hash` 缓存绑定 | `POST /api/timber/features` | `src/timber_kiln_feats/wood_ver_bridge/` | `tests/test_wood_ver_bridge.py` |
| `humidity_welford` | 干湿球温差与含水率流式 Welford 统计归约及零方差/空桶防护 | `POST /api/timber/features` | `src/timber_kiln_feats/humidity_welford/` | `tests/test_humidity_welford.py` |
| `sensor_out_mux` | 三级离线探头降级与 Helmholtz 热力学自由能 OOD 拒判 | `CLI degraded` / `POST /api/timber/features` | `src/timber_kiln_feats/sensor_out_mux/` | `tests/test_sensor_out_mux.py` |
| `kiln_frame_pack` | 含有效位置掩码的批不变排程特征帧打包 | `CLI assemble` / `POST /api/timber/features` | `src/timber_kiln_feats/kiln_frame_pack/` | `tests/test_kiln_frame_pack.py` |
| `wood_feat_vault` | SQLite WAL 乐观锁契约升版/回滚与 `config_hash` 传播失效 | `CLI upgrade` / `POST /api/timber/schema/upgrade` | `src/timber_kiln_feats/wood_feat_vault/` | `tests/test_wood_feat_vault.py` |
| `timber_feat_log` | 特征帧与断流兜底审计归档及原子 JSON 导出 | `CLI logs` / `GET /api/timber/logs` | `src/timber_kiln_feats/timber_feat_log/` | `tests/test_timber_feat_log.py` |
| `probe_recall` | 已发布探头读数撤回、同窑跨区暂停/重算影响判定、读写锁并发与幂等重放 | `CLI recall/replay/resolve-suspended` / `POST /api/timber/probe-recall` | `src/timber_kiln_feats/probe_recall/` | `tests/test_probe_recall.py`、`tests/test_probe_recall_engine.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 排程时刻之后的传感/开裂标签混入 | 未来开裂率泄露进历史排程特征导致线上离线指标失真 | 统一转为 UTC 时间戳并执行严格截断，仅保留 `ts <= schedule_ts` 遥测与历史标签 | `src/timber_kiln_feats/lumber_cut_guard/temporal_dag_guard.py` | `tests/test_lumber_cut_guard.py::TestLumberCutGuard::test_future_crack_label_blocked` |
| 衍生特征依赖图出现环或自引用 | 递归拓扑排序栈溢出或死循环 | 显式迭代三色 DFS 栈检测自环与多跳环，输出完整环路与 `E_DAG_CYCLE` | `src/timber_kiln_feats/lumber_cut_guard/temporal_dag_guard.py` | `tests/test_lumber_cut_guard.py::TestLumberCutGuard::test_iterative_cycle_detection_deep_chain` |
| 大偏移温度序列或零方差特征归一 | `E[x^2]-E[x]^2` 负方差 `NaN` 或常数列除零崩溃 | 单趟 Welford 增量更新 `M2`，`eps` 置于 `sqrt(var + eps)` 内并显式返回空桶码 | `src/timber_kiln_feats/humidity_welford/psychro_welford.py` | `tests/test_humidity_welford.py::TestHumidityWelford::test_large_offset_cancellation_vs_naive` |
| 探头断流或物理不可能读数（湿球高于干球） | 错误传感值或未校准高置信读数误导排程温度 | 三级降级链结合 Helmholtz 自由能 OOD 检验与温度缩放置信度校准 | `src/timber_kiln_feats/sensor_out_mux/probe_fallback_engine.py` | `tests/test_sensor_out_mux.py::TestSensorOutMux::test_ood_impossible_psychrometric_rejected` |
| 混合区段数动态 Padding 拼批推理 | 补零槽位污染均值/池化结果致 `batch=1` 与大批量不一致 | 严格按样本 `valid_mask` 隔离池化并冻结推理期 Welford 统计量 | `src/timber_kiln_feats/kiln_frame_pack/batch_frame_packer.py` | `tests/test_kiln_frame_pack.py::TestKilnFramePack::test_batch_invariance_single_vs_dynamic` |
| 并发提交陈旧契约版本号或改参复用旧缓存 | 旧版覆盖当前配置或升级后命中陈旧桥接特征 | SQLite `BEGIN IMMEDIATE` 校验 `expected_version` 并通过 `config_hash` 广播失效 | `src/timber_kiln_feats/wood_feat_vault/contract_registry.py` | `tests/test_wood_feat_vault.py::TestWoodFeatVault::test_stale_version_rejected_optimistically` |
| 已发布探头读数撤回与特征组装并发，或撤回一支连带动到外区合成读数 | 撤回后新帧仍含失效读数；或简单停整窑耽误仍有独立读数的区 | 写者优先读写锁线性化撤回/组装，按血缘区分 `RECOMPUTE`（本区 live）与 `SUSPEND`（外区 peer 合成），独立区不动；`idempotency_key` 防重复改动，批次快照支持原帧复盘重放 | `src/timber_kiln_feats/probe_recall/` | `tests/test_probe_recall_engine.py::TestProbeRecallEngine::test_concurrent_assembly_and_recall_are_linearized` |

## 4. 核心一致性与工程不变式
- **时间因果不变式**：任意排程时间点 `schedule_ts` 之后发生的开裂标签或传感器采样被增删改时，排程特征帧输出保持逐位不变。
- **批不变性与配置传播一致性**：单样本（`batch=1`）与多窑区动态 Padding 拼批的有效槽位特征绝对差严格 `< 1e-9`；当 `wood_feat_vault` 变更 `contract_version` 或树种参数生成新的 `config_hash` 时，`wood_ver_bridge`、`sensor_out_mux` 与 `timber_feat_log` 缓存同步失效。
- **持久化与降级安全**：核心存储采用 SQLite WAL + 原子文件替换（`NamedTemporaryFile` + `os.replace`）；当导出路径不可写时返回结构化降级标记而不静默丢弃结果。
- **撤回一致性与可复现不变式**：撤回写事务与组装读事务经写者优先读写锁线性化，撤回生效后发布的特征帧不含该读数；同窑撤回只暂停/重算血缘命中的窑区（本区 live 重算、外区 peer 合成暂停），独立读数窑区不受影响；同 `idempotency_key` 重试不产生第二次结果改动；原始批次请求快照与归档行不可变，复盘重放可逐位复现原排程结果。

## 5. 当前范围与运行边界
- 全工程仅依赖 Python 3.11 标准库，无需外部数据库、消息队列或网络权重下载，原生适配 M 系列 Mac (`linux/arm64`) 与离线容器。
- 非目标范围：不直接下发 PLC 硬件阀门控制指令，仅面向干燥排程推荐模型产出标准化、可审计的在线特征帧。
