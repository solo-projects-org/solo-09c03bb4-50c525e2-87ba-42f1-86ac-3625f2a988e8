# 固件换分后定点参数核查 API — 实现与试跑报告

任务：质检相机换固件后，导出置信分与原始报数对不上。在既有 AUC Audit API
（FastAPI + 内存快照）上新增一个 API，判断一批工件能否用**同一套定点参数**
解释：原分 `s` 经 `floor((p·s+b)/q)` 变为导出整数分，`p/q` 为最多 64 组候选
（`1 ≤ p,q ≤ 10^9`），整数 `b` 全批共用；服务端只使用传入快照号对应的同一份
生效原报数；快照过期、片号集合不符、任一片正负例总数不符都要说明原因并退回；
每个比例返回可行整数 `b` 的闭区间（无解留空）；全批无解时点名单独无解的片，
或说明各片单独有解但不能共用；支持合计十万档；计数等倍放大时区间与结论不变；
Docker Compose 启动；附负分与跨片冲突样例。

## 1. 需求对照

| 需求 | 落地位置 | 状态 |
| --- | --- | --- |
| 传入 `/audit` 返回的快照号 | 请求字段 `snapshot_version`（兼容别名 `snapshot_id`/`snapshot`） | ✅ |
| 各片导出整数分直方图 | `pieces[].piece_id` + `bins[]{score,positives,negatives}`，`score` 允许负数；兼容 `shards`/`shard_id`/`histogram` | ✅ |
| 最多 64 组 `p/q`，范围 1..10^9 | `RatioIn` 严格模型 `Field(ge=1, le=10**9)`，列表 `1..64` | ✅ |
| 编码公式 `floor((p·s+b)/q)`，`b` 全批共用 | `app/encoding.py` 全程 Python 整数 `//`（对负数也是 floor） | ✅ |
| 只用同一份生效原报数 | 端点开头取一次 `store.snapshot()` 不可变引用，所有原报数均来自该快照 | ✅ |
| 快照号过期/不存在/无快照 → 原因并退回 | 409 + `reason_code`：`snapshot_expired` / `snapshot_unknown` / `snapshot_unavailable`，`detail` 中文说明并带 `context` | ✅ |
| 片号集合不符 → 退回 | 409 `piece_set_mismatch`，给出 `missing_piece_ids`/`extra_piece_ids` | ✅ |
| 任一片正负例总数不符 → 退回 | 409 `piece_totals_mismatch`，给出原/导双方 `(pos,neg)` | ✅ |
| 每个比例给出可行 `b` 的闭区间，无解留空 | `results[].interval = [lo,hi] | null`，另有 `b_lower/b_upper`；片级同样返回 | ✅ |
| 每片每档正负例计数都须吻合 | 累计向量对齐 + 逐档聚合比对（算法见下），合并档也按聚合计数校验 | ✅ |
| 全批无解：点名单独无解的片 | `failure_kind="piece_unsolvable"` + `unsolvable_piece_ids` + 每片 `reason/detail` | ✅ |
| 或：各片单独有解但不能共用 | `failure_kind="cross_piece_conflict"`，附各片区间与中文说明 | ✅ |
| 原报数+导出合计十万档 | 核心复杂度 `O(64·总档数)`；100k 档实测见 §4 | ✅ |
| 两边各档计数等倍放大，区间/结论不变 | 纯整数、与计数幅值无关；参数化 property 测试（×1/2/7/1000）+ HTTP 端到端 ×50 测试 | ✅ |
| Docker Compose 启动 | 既有 `docker-compose.yml`/`Dockerfile` 无需改；新模块随 `pip install .` 打包（已验证） | ⚠️ 本机无 Docker 守护进程，未实际 `compose up`（见 §6） |
| 负分 API 样例 | `samples/encoding_negative_scores.json` + demo | ✅ |
| 跨片冲突 API 样例 | `samples/encoding_cross_piece_conflict.json` + demo | ✅ |
| 收尾核对改动并试跑、写明结果与余项 | 本报告 + 全量 pytest + 真实 uvicorn/curl 试跑 | ✅ |

## 2. 实现清单

**修改的既有文件（与 HEAD 归档逐字节比对，仅这 3 个既有文件变化）**

- `app/models.py`：新增 `EncodingBinIn / RatioIn / PieceCheckIn /
  EncodingCheckIn / PieceEncodingOut / RatioEncodingOut /
  EncodingCheckOut / EncodingRejectedOut`。沿用项目 `strict=True` +
  `extra="forbid"` 约定；`p/q` 与列表长度用 Pydantic 约束；`model_validator`
  拒绝重复片号；用 `AliasChoices` 兼容 `shard_id`/`histogram`/`candidates`
  等既有词汇。
- `app/main.py`：
  - 新增全局异常处理器，把 `EncodingRejected` 渲染为
    `409 {"detail","reason_code","context"}`；
  - 新增 `POST /audit/encoding-check`（OpenAPI 主路径）与隐藏别名
    `POST /encoding-check`，同一处理函数；
  - `_run_encoding_check()` 依次执行三道一致性闸门，再规范化导出直方图、
    核对每片总数、调用核心并把 dataclass 结果映射为响应模型；
  - 应用版本号 `1.0.0 → 1.1.0`，描述补充新端点。
- `README.md`：新增 *Firmware encoding audit* 章节（契约、语义、数学、
  样例、复跑命令），更新端点表、测试数、Layout、Not-done。

**新增文件**

- `app/encoding.py`（约 560 行，含文档字符串）：纯标准库核心，无浮点、
  无第三方依赖。
  - `canonical_histogram()`：严格域校验 + 排序 + 去重 + 丢弃全零行；
  - `align_piece()`：用正/负累计计数向量把有序原分档唯一对齐到有序导出档
    （支持多原档 floor 合并到一个导出档），失败返回
    `AlignmentFailure(count_alignment_mismatch|total_count_mismatch)`；
  - `b_interval_for_alignment()`：对每对对齐 `(s→t)` 求整数窗口
    `[t·q−p·s, (t+1)·q−p·s−1]` 并取交集；
  - `evaluate_batch()`：每片只对齐一次（与比例无关），对 64 个比例逐片求
    区间、再跨片取交集，产出 `RatioVerdict`（可行区间 /
    `piece_unsolvable` / `cross_piece_conflict`）与中文 `conclusion`。
- `tests/test_encoding_core.py`（56 项）：独立暴力枚举 oracle
  （在由最小/最大对齐分导出的安全 `b` 范围内逐个 `//` 编码并整直方图比对）；
  40 个随机种子 × 多比例的区间逐点等价；批量交集 oracle；负分/负原分/
  floor 并档/宽区间/对齐失败/窗口矛盾等手算例；×1/2/7/1000 缩放不变；
  100k 档 + 64 比例性能；`p,q=10^9` 与超大分精确性；规范化规则。
- `tests/test_encoding_api.py`（11 项）：TestClient 全链路；负分快乐路径；
  跨片冲突；单片对齐失败点名；跨片区间交集；三类 409 闸门与 context；
  422 矩阵（空比例/超 64/越界 p,q/浮点/布尔/负计数/未知字段/重复片号/
  重复档）；别名与短路径；HTTP 层 ×50 缩放不变；100k 档 API 调用。
- `tests/test_encoding_samples.py`（4 项）：把 `samples/encoding_*.json`
  四个夹具逐个在全新 `store` 上经真实 API 跑一遍，断言与夹具 `expected`
  （生成器用独立暴力 oracle 算出并与核心互校）完全一致，并对负分/冲突
  样例做专项断言。
- `scripts/make_encoding_samples.py`：确定性生成 4 个样例夹具；生成时用
  自带暴力 oracle 计算期望，并 `assert` 与 `app.encoding.evaluate_batch`
  一致；无时间戳，可字节复现。
- `scripts/encoding_demo.sh`：对**一个**样例走真实 HTTP：健康检查 →
  确认服务全新（`/audit` 409，沿用 `demo.sh` 约定）→  POST `setup_reports`
  → 取 `snapshot_version` 注入请求体 → POST 新端点 → 美化输出 → 用夹具
  期望逐项断言。
- `scripts/encoding_demo_all.sh`：顺序跑全部 4 个样例，每个样例隔离状态：
  有 Docker Compose 就 `docker compose restart auc-audit` 并等健康；否则
  临时起本地 uvicorn（本环境即用此路径完成试跑），结束自动清理。
- `samples/encoding_negative_scores.json`、
  `samples/encoding_cross_piece_conflict.json`、
  `samples/encoding_shared_interval.json`、
  `samples/encoding_piece_unsolvable.json`。

未改动：`app/metrics.py`、`app/store.py`、`app/sampling.py`、
`Dockerfile`、`docker-compose.yml`、`pyproject.toml`、既有 4 个测试与
2 个 AUC 样例、`scripts/demo.sh` 等（已用 `git show HEAD:<file> | cmp`
逐一确认字节相同）。

## 3. 算法正确性要点

1. 编码 `f(b,s)=floor((p s+b)/q)` 在 `p,q>0` 时对 `s` 单调不减；其原像为
   整数区间，因此有序原分档被切成若干**连续组**，按序落到有序导出档。
2. 精确直方图相等要求每组原档聚合的 `(pos,neg)` 等于对应导出档。规范后
   每个原档至少有一个计数非零，故累计向量 `C_i=(Σpos,Σneg)` 两两不同；
   导出累计边界 `D_j` 必须落在 `C_i` 上，且该对齐**唯一**（不存在多对齐
   歧义）。找不到边界即任何 `b`、任何比例都无法对齐 → 直接判单片
   `count_alignment_mismatch`。
3. 对对齐对 `s→t`，由 `t ≤ (p s+b)/q < t+1` 且 `q>0` 得整数窗口
   `tq−ps ≤ b ≤ (t+1)q−ps−1`（负数情形同样成立，因为用的是 floor）。
   片区间 = 所有窗口交集（单点也是闭区间 `[x,x]`）；批区间 = 各片区间
   交集。交集为空时再区分：有片区间为空 → 点名该片；否则为跨片冲突。
4. 全部运算为任意精度整数；计数整体乘 `k` 只把累计向量与聚合值同乘 `k`，
   对齐下标与分数窗口（只含 `s,t,p,q`）完全不变，故区间和结论不变。
   测试中的随机暴力 oracle 对 40 个种子 × 多比例枚举了安全范围内的全部
   `b`，证明核心给出的闭区间与可行整数集合**逐点一致且无缺口**。

## 4. 实测结果（本环境，2026-12-08）

环境：Python 3.11.2；初始无 pip / 无 Docker（无 `docker` 二进制、无
`/var/run/docker.sock`、无 root/sudo）；网络可用。用 get-pip 引导 pip 26.3
后 `--user --break-system-packages` 安装 fastapi 0.165.2、pydantic 2.14.4、
pytest 9.2.0、httpx 等。

- **基线**：改动前 `python3 -m pytest -q` → `25 passed`（既有 AUC 套件）。
- **最终全量**：`python3 -m pytest -q` → **`96 passed, 1 warning`**
  （warning 仅为 Starlette/httpx TestClient 弃用提示，与本次改动无关）。
  分布：`test_api.py` 9、`test_metrics.py` 11、`test_bruteforce.py` 2、
  `test_samples.py` 3（既有 25）；`test_encoding_core.py` 56、
  `test_encoding_api.py` 11、`test_encoding_samples.py` 4（新增 71）。
- **规模性能**（一次性实测）：3 片共 50,000 个原档 + 50,000 个导出档
  （合计 100,000 档）、64 个比例（含 `1` 与 `10^9` 边界），
  `evaluate_batch` 耗时 **约 1.21 s**；其中真实比例 `1/1,b=1000` 精确返回
  `[1000,1000]`。经 TestClient 走完整 HTTP/Pydantic 链路的 100k 档 +
  4 比例调用 **428 ms，HTTP 200**，首比例 `interval=[7,7]` 正确。
- **样例试跑（真实 uvicorn + curl，`scripts/encoding_demo_all.sh`，退出码 0）**：
  - `encoding_negative_scores.json`：`1/1 → [-100,-100] feasible`；
    `2/1`、`1/2 → null / piece_unsolvable`；三项断言通过。
  - `encoding_cross_piece_conflict.json`：`1/1` 与 `1/2` 均
    `cross_piece_conflict`；片区间 `[5,5]` vs `[9,9]`、`[11,11]` vs
    `[19,19]`；断言通过。
  - `encoding_shared_interval.json`：`1/10 → [5,7]`（含 floor 并档聚合）；
    `1/1 → piece_unsolvable（piece-merge）`；断言通过。
  - `encoding_piece_unsolvable.json`：`1/1`、`9/2` 均
    `piece_unsolvable / count_alignment_mismatch`，点名
    `piece-bad-align`；断言通过。
  - 结尾打印 `All encoding samples passed.`，无残留 uvicorn 进程/临时日志。
- **既有流程回归**：对真实 uvicorn（127.0.0.1:8011）运行未改动的
  `scripts/demo.sh`，退出码 0：小样本 AUC=0.25（精确 1/4）、6 对；
  四分片 + 小样本合计 AUC=`0.56965944272445823`、323 对、within 61、
  cross 262；晚到修订使快照到 v6、版本 2；负计数修订返回 409 且旧版本
  保留。
- **打包/Dockerfile 路径**：`python3 -m pip install --user --break-system-packages .`
  成功，安装后的 `app/encoding.py` 位于 site-packages（即 Dockerfile
  `RUN pip install .` 会把新模块装入镜像）；`python3 -m compileall app scripts tests`
  通过；`/openapi.json` 返回 200 且包含 `/audit/encoding-check` 与新 schema。
- **夹具再生成**：`python3 -I scripts/make_encoding_samples.py` 正常输出
  4 个文件与每组比例的期望，生成过程内置的 core↔brute 互校断言全部通过。

## 5. 复现方式

```bash
# 自动化（无需 Docker）
python3 -m pip install -e '.[test]'   # 或安装 fastapi/pydantic/pytest/httpx
python3 -m pytest -q                  # 96 passed

# 样例夹具（已提交；如需重建）
python3 -I scripts/make_encoding_samples.py

# Docker Compose（任务指定路径；本环境无 Docker 未实际执行）
docker compose up -d --build
./scripts/encoding_demo.sh samples/encoding_negative_scores.json
docker compose restart
./scripts/encoding_demo.sh samples/encoding_cross_piece_conflict.json
# 或一键四场景（有 Docker 用 restart 隔离；无 Docker 自动起本地 uvicorn）
./scripts/encoding_demo_all.sh
```

手工 curl 要点：先 `POST /shards/<片号>/report` 灌入样例 `setup_reports`，
再 `GET /audit` 取 `snapshot_version`，把它填入 `encoding_check` 体后
`POST /audit/encoding-check`。

## 6. 余项与限制（如实说明）

1. **Docker 未在本环境实际启动**：容器内无 docker CLI、无 daemon socket、
   无 sudo，故 `docker compose up --build` 与镜像构建未执行；已用
   `pip install .` 验证打包内容、用真实 uvicorn+curl 验证运行时与 compose
   所用同一 CMD（`uvicorn app.main:app`）。在有 Docker 的环境应按 §5
   再跑一次 `encoding_demo_all.sh`（脚本会走 `docker compose restart`
   隔离各场景）。
2. **快照只保留当前生效版本**：按需求“过期即退回”实现，旧快照号不会被
   回放核查；若将来要审计历史快照，需要在 `ReportStore` 增加快照保留。
3. **状态仍为进程内存、单 worker**（与基线一致）：多副本/重启不共享；
   demo 多场景依赖重启或每场景全新进程，`encoding_demo_all.sh` 已自动处理。
4. **API 契约为本次新设计**：任务未规定路径/字段名，主契约取
   `POST /audit/encoding-check` + `snapshot_version/pieces/piece_id/bins/
   ratios{p,q}`（与仓库既有词汇一致），并加了 `shards/shard_id/histogram/
   candidates/snapshot_id` 别名与 `/encoding-check` 短路径以降低对接成本；
   若质检组/评测方已有固定契约，按其字段名做一层薄适配即可，核心
   `app/encoding.py` 与传输解耦，可直接复用。
5. 候选比例若重复提交会返回重复结果项（不影响正确性）；`b` 无范围限制，
   极端大 `s`（远超 10^9）下用 Python 大整数精确计算，响应 JSON 为整数。
6. 未做 git 提交（用户未要求）；工作区在会话开始时即处于索引中归档文件
   标记为删除、工作区同名文件为未跟踪的特殊状态（环境归档方式所致），
   本次改动未改变该 git 索引状态。
