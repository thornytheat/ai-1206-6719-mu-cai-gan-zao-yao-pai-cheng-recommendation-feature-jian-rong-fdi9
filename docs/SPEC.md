# 木材干燥窑排程推荐特征契约与算法规格 (`SPEC`)

## 1. 数据契约与时序窗口定义

### 1.1 时间戳与 Point-in-Time 截断规则
- 所有输入时间戳（支持 `Z` 与 `+HH:MM` 偏移）统一归一化至 UTC Unix 秒（`float` / `int`）。
- 给定排程决策基准时间 `schedule_ts` 与回溯窗口 `lookback_sec`：
  - 有效历史传感窗口定义为半开区间 `[window_start, schedule_ts)`，其中 `window_start = schedule_ts - lookback_sec`。
  - 边界时刻 `ts == schedule_ts` 的传感器实时采样允许进入当前快照（`ts <= schedule_ts`），但 **任何 `ts > schedule_ts` 的传感读数及全部排程后开裂检验标签（`crack_label_ts > schedule_ts`）必须被强制隔离拦截** 并计入 `leakage_blocked_count`。

### 1.2 树种特征契约代际定义
| 版本号 | 契约代号 | 核心特征字段 | 物理单位与约束 |
|---|---|---|---|
| `v1` | `v1_core_moisture` | `dry_bulb_c`, `wet_bulb_c`, `core_mc_pct`, `shell_mc_pct` | 温度 `°C`，含水率 `%` (`[0, 200]`) |
| `v2` | `v2_emc_gradient` | 含 `v1` 全部字段 + `wet_bulb_depression_c`, `emc_pct`, `moisture_gradient_pct_per_mm` | 干湿球温差 `°C`，梯度 `%/mm` |
| `v3` | `v3_species_stress_curve` | 含 `v2` 全部字段 + `fiber_saturation_ratio`, `stress_index`, `target_mc_delta` | 无量纲应力指数与目标含水率差 `%` |

## 2. 核心数学与物理公式

### 2.1 干湿球平衡含水率 (EMC) 与厚度水分梯度
设干球温度为 $T_d$（`°C`）、湿球温度为 $T_w$（`°C`），板材厚度为 $h$（`mm`），干湿球温差 $\Delta T = T_d - T_w$：
- 饱和水汽压近似（Magnus 公式）：$e_s(T) = 0.61078 \exp\left(\frac{17.27 T}{T + 237.3}\right)$
- 实际水汽压（Psychrometric 方程）：$e_a = e_s(T_w) - 0.000662 \cdot 101.325 \cdot (T_d - T_w)$
- 相对湿度 $RH = \text{clamp}\left(\frac{e_a}{e_s(T_d)}, 0.01, 1.0\right)$
- 平衡含水率（Hailwood-Horrobin 公制单水合-多水合模型，温度为摄氏度 $T_d$）：
  $$W = 349 + 1.29 T_d + 0.0135 T_d^2,\quad K = 0.805 + 0.000736 T_d - 0.00000273 T_d^2$$
  $$K_1 = 6.27 - 0.00938 T_d - 0.000303 T_d^2,\quad K_2 = 1.91 + 0.0407 T_d - 0.000293 T_d^2$$
  $$EMC(\%) = \frac{1800}{W} \left(\frac{K \cdot RH}{1 - K \cdot RH} + \frac{K_1 K \cdot RH + 2 K_1 K_2 K^2 RH^2}{1 + K_1 K \cdot RH + K_1 K_2 K^2 RH^2}\right)$$
- 水分梯度：$\nabla M = \frac{M_{\text{core}} - M_{\text{shell}}}{\max(h, 1.0)}$
- 纤维饱和度比：$R_{\text{fsp}} = \frac{M_{\text{core}}}{M_{\text{fsp,species}}}$
- 干燥应力指数：$S_{\text{stress}} = \text{crack\_sensitivity} \cdot \frac{E_{\text{species}}}{10000} \cdot |\nabla M| \cdot \left(1 + \max(0, R_{\text{fsp}} - 0.5)\right)$

### 2.2 Welford 流式统计归约与 Chan 批合并
单趟增量更新：
$$\delta_n = x_n - \mu_{n-1},\quad \mu_n = \mu_{n-1} + \frac{\delta_n}{n},\quad \delta_n' = x_n - \mu_n,\quad M_{2,n} = M_{2,n-1} + \delta_n \delta_n'$$
样本方差（`ddof=0` 总体或 `ddof=1` 无偏）：$\sigma = \sqrt{\max(0, M_2 / n) + \varepsilon}$，其中 $\varepsilon = 10^{-6}$。
- 当 $n = 0$ 时返回显式空状态码 `EMPTY_PROBE_STREAM`，不发生 `0/0`。
- 当方差为 0（常数特征）时，$\frac{x - \mu}{\sqrt{0 + \varepsilon}}$ 受阈值保护或当 `std_raw == 0` 且 `x == mu` 时精确归零为 `0.0`。

### 2.3 三级探头兜底与 Helmholtz 热力学 OOD 检验
按优先级选择探头读数：
1. `live_probe`：本窑区在线探头，且 `0 <= schedule_ts - probe_ts <= max_live_probe_age_sec` 且通过 OOD 检验；
2. `chamber_peer_probe`：同干燥室邻近可用探头加权均值，且 `age <= max_peer_probe_age_sec` 且通过 OOD 检验；
3. `timber_species_baseline`：查 `kiln_species_catalog.json` 对应树种标准基准参数。

Helmholtz 自由能偏差评分 $E_{\text{ood}}$：
- 硬物理违例（`wet_bulb_c > dry_bulb_c`、`dry_bulb_c < -50`、`core_mc_pct < 0` 或 `core_mc_pct > 200`、非有限值 `NaN/Inf`）直接判定 $E_{\text{ood}} \ge 25.0$ 并置 `ood_rejected = True`。
- 连续热力学偏差：基于干球温度与温差相对于树种安全包络的标准化二次势能与干燥化学势残差之和；校准后置信度 $p = \sigma(-E_{\text{ood}} / \tau)$，超过门限 `ood_energy_threshold` 即拒判并触发降级。

### 2.4 批不变特征帧打包误差界
对于任意窑区数 $Z \le Z_{\max}$ 的样本，仅在 `valid_mask[z] == 1` 位置执行 Welford 归一化与加权池化，Padding 位置强制填 `0.0`。单样本推理（`batch=1`）与混合动态 Padding 批推理（`batch=N`）在全部有效槽位上的最大绝对误差满足：
$$\max |F_{\text{single}} - F_{\text{batched}}| < 10^{-9}$$

## 3. 版本乐观锁与 `config_hash` 传播
- `wood_feat_vault` 使用 SQLite `PRAGMA journal_mode=WAL` 与 `BEGIN IMMEDIATE` 事务检查 `expected_version == current_version`。
- 每次升级或回滚更新单调递增的事务修订序与契约版本后，按规范 JSON 序列化（`sort_keys=True`）计算 SHA-256 `config_hash`，并触发下游 `wood_ver_bridge`、`sensor_out_mux` 与 `timber_feat_log` 的缓存失效钩子。

## 4. 退化与错误原因码表
| 原因码 | 所属模块 | 含义与处理语义 |
|---|---|---|
| `E_FUTURE_LEAKAGE_BLOCKED` | `lumber_cut_guard` | 截断 `ts > schedule_ts` 的传感器读数或未来开裂率标签 |
| `E_DAG_CYCLE` | `lumber_cut_guard` | 衍生特征依赖图存在环路或自引用 |
| `E_UNSUPPORTED_SCHEMA_VERSION` | `wood_ver_bridge` | 请求了未注册的契约版本号 |
| `EMPTY_PROBE_STREAM` | `humidity_welford` / `sensor_out_mux` | 有效探头或标签桶计数为 0 |
| `ZERO_POSITIVE_LABELS` | `humidity_welford` | 极度失衡桶中正样本（开裂）数量为 0 |
| `E_OOD_THERMODYNAMIC_VIOLATION` | `sensor_out_mux` | 探头读数违反热力学或含水率物理边界 |
| `E_STALE_CONTRACT_VERSION` | `wood_feat_vault` | 乐观锁提交的 `expected_version` 落后于库内最新版本 |
| `E_EXPORT_READONLY_FALLBACK` | `timber_feat_log` | 目标导出目录不可写，已记录回退诊断结果 |
| `E_RECALL_HOME_ZONE_LIVE_READING` | `probe_recall` | 撤回读数是本区 `live_probe` 直接选用读数，该窑区结果判定为 `RECOMPUTE`（同窑其它独立区不停用） |
| `E_RECALL_PEER_COMPOSITE_CONTAMINATED` | `probe_recall` | 撤回读数经 `chamber_peer_probe` 加权合成进了外区结果，该外区结果判定为 `SUSPEND`，待剔除该读数后重放 |
| `E_RECALL_RESULT_ALREADY_IMPACTED` | `probe_recall` | 该排程结果已被更早的撤回置为 `SUSPENDED`/`RECOMPUTED`，本次撤回不重复改动 |
| `E_RECALL_IDEMPOTENT_RETRY` | `probe_recall` | 相同 `idempotency_key` 的撤回重试，直接回放首次结论，不二次改动排程结果 |
| `E_RECALL_UNKNOWN_READING` | `probe_recall` | 目标读数从未被任何排程特征组装观测到，无法撤回 |
| `E_RECALL_FINGERPRINT_CONFLICT` | `probe_recall` | 请求携带的 `expected_fingerprint` 与已发布读数指纹不一致，拒绝撤回 |
| `E_RECALL_BATCH_NOT_FOUND` | `probe_recall` | 重放/重算引用了不存在的组装批次快照 |

## 5. 已发布探头读数撤回（`probe_recall`）

### 5.1 撤回入口与并发顺序
- 撤回从排程特征组装入口切入：`assemble_features` 在读侧（多读并发）执行，撤回事务在写侧独占执行，使用纯标准库写者优先读写锁线性化。
- 写者等待期间新进入的组装读侧阻塞，故「撤回生效后发布的任何特征帧」都不可能再包含该读数；组装开始时刻快照已撤回读数集合（`kiln_id, zone_id, probe_id, ts_utc_sec`），在 guard 的 Point-in-Time 过滤之后再做撤回过滤。
- 读数身份四元组与测量值经规范 JSON（`sort_keys=True`）计算 SHA-256 指纹；同一读数可被多个批次观测，`kiln_probe_readings` 以身份四元组去重保存。

### 5.2 暂停 / 重算判定（不搞整窑一刀切）
对每个已发布窑区结果，依据其血缘 `source_reading_keys` 判定：
1. 撤回读数不属于该结果血缘 → 无影响（含独立读数的窑区继续可用）；
2. 本窑区以 `live_probe` 直接发布该读数 → `RECOMPUTE`：仍有同窑 peer / 树种基线等可用兜底，产出修正结果而不停整窑；
3. 该读数仅经 `chamber_peer_probe` 合成进外区 → `SUSPEND`：合成结果受污染，暂停服务直至剔除该读数重放；
4. 结果已处于 `SUSPENDED`/`RECOMPUTED` → 标记 `E_RECALL_RESULT_ALREADY_IMPACTED`，绝不重复改动。
影响表 `kiln_recall_impacts` 对 `(recall_id, batch, archive, zone)` 建唯一约束，血缘生命周期状态为 `PUBLISHED -> SUSPENDED/RECOMPUTED`。

### 5.3 幂等与可复现
- 撤回以 `idempotency_key` 唯一约束保证幂等：重试返回 `idempotent_replay=True` 的首次结论，影响行数与血缘状态不发生二次变化。
- 每次组装在 `kiln_assembly_batches` 保存不可变原始请求快照，并逐区保存血缘；复盘 `replay_assembly_batch` 用同一原始请求重放——无撤回时与原帧逐位一致，撤回生效后产出剔除该读数的修正帧，而原始 `kiln_feature_archive` 归档行保持不变、仍可查询复现。
