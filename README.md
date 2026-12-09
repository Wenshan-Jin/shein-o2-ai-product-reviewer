# O2 AI 商品审核官｜参赛源码与冻结产物交付包（`code_package`）

本目录为可独立运行的最小完整交付包，实现 SHEIN AI 创新挑战赛 O2 赛道执行协议 `1.3.1` 的五类核心命令（`build` / `infer` / `annotate` / `iterate` / `evaluate`）、保护集门禁（`gate` / `activate` / `rollback`）与本地 Web 工作台（`workbench`）。

- 代码内无任何本机绝对路径或历史开发目录依赖；
- 官方规则包、公开数据集与校验器目录均支持通过命令行参数显式传入（位于官方资料包内时亦可自动向上探测）；
- 随包内置 `official/`（与官方 `02_协议与评分/校验工具/` 核心模块一致）与冻结基线产物 `baseline/`，脱离外部目录亦可独立运行核心命令。

---

## 1. 环境准备与依赖安装

在 `code_package/` 目录下执行：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
chmod +x ./run.sh
```

> 若系统内已有包含依赖的 Python 环境，也可通过 `PYTHON=/path/to/python bash ./run.sh ...` 直接运行。

---

## 2. 协议 1.3.1 五类命令复跑与官方校验

以下示例使用环境变量 `DATA_ROOT` 指向官方赛题资料包根目录（若当前目录即位于 `<资料包>/11_最终参赛交付包/code_package`，则 `DATA_ROOT="../.."`；若将 `code_package` 单独解压到任意目录，请将 `DATA_ROOT` 改为资料包实际路径，或直接传入具体文件路径）。

```bash
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1
export DATA_ROOT="../.."
PY="./.venv/bin/python"
```

### 2.1 `build`：从规则与配置构建可执行产物

```bash
$PY cli.py build \
  --rules "$DATA_ROOT/04_最小对接样例/rules.jsonl" \
  --config ./config.json \
  --out ./out_verify/built_artifacts
```

* 若需验证全量 60 条进阶规则构建，可将 `--rules` 替换为 `"$DATA_ROOT/01_规则包/进阶规则60条.jsonl"`。
* 可选传入 `--validator-dir "$DATA_ROOT/02_协议与评分/校验工具"` 指定外部官方校验器目录。

### 2.2 `infer`：加载冻结产物执行审核推理 + 官方校验

```bash
$PY cli.py infer \
  --input "$DATA_ROOT/03_公开开发集/inputs/audit_inputs.jsonl" \
  --artifacts ./baseline \
  --rule-dir "$DATA_ROOT/01_规则包" \
  --out ./out_verify/predictions.jsonl

# 官方提交格式与质量指标校验（A / U / Q）
$PY "$DATA_ROOT/02_协议与评分/校验工具/validate_submission.py" \
  --inputs "$DATA_ROOT/03_公开开发集/inputs/audit_inputs.jsonl" \
  --predictions ./out_verify/predictions.jsonl \
  --references "$DATA_ROOT/03_公开开发集/references/audit_gold.jsonl" \
  --out ./out_verify/validation.json
```

* 也可直接使用统一脚本入口：`bash ./run.sh infer --input ... --artifacts ./baseline --out ...`

### 2.3 `annotate`：证据字段定位标注 + 官方校验

```bash
$PY cli.py annotate \
  --input "$DATA_ROOT/03_公开开发集/标注样例/inputs/tasks.jsonl" \
  --targets "$DATA_ROOT/03_公开开发集/标注样例/inputs/targets.jsonl" \
  --artifacts ./baseline \
  --rule-dir "$DATA_ROOT/01_规则包" \
  --out ./out_verify/annotations.jsonl

# 官方标注校验（IoU >= 0.5 与字段/状态/标签核验）
$PY "$DATA_ROOT/02_协议与评分/校验工具/validate_annotations.py" \
  --inputs "$DATA_ROOT/03_公开开发集/标注样例/inputs/tasks.jsonl" \
  --targets "$DATA_ROOT/03_公开开发集/标注样例/inputs/targets.jsonl" \
  --predictions ./out_verify/annotations.jsonl \
  --references "$DATA_ROOT/03_公开开发集/标注样例/references/annotation_gold.jsonl"
```

### 2.4 `evaluate`：沙箱隔离运行双评估插件

```bash
# 1) 结论质量插件（A / U / Q、error / invalid / missing）
$PY cli.py evaluate \
  --plugin conclusion \
  --inputs "$DATA_ROOT/03_公开开发集/inputs/audit_inputs.jsonl" \
  --outputs ./out_verify/predictions.jsonl \
  --references "$DATA_ROOT/03_公开开发集/references/audit_gold.jsonl" \
  --out ./out_verify/plugin_conclusion_report.json

# 2) 证据核验插件（引用合法性与原图 OCR 事实核验）
$PY cli.py evaluate \
  --plugin evidence \
  --inputs "$DATA_ROOT/03_公开开发集/inputs/audit_inputs.jsonl" \
  --outputs ./out_verify/predictions.jsonl \
  --references "$DATA_ROOT/03_公开开发集/references/audit_gold.jsonl" \
  --out ./out_verify/plugin_evidence_report.json
```

* 支持 `--compare-outputs <baseline_predictions.jsonl>` 进行版本间指标与 `regressed/fixed` 集合对比。
* 支持故障隔离测试：`--plugin crash`（插件异常捕获）与 `--plugin timeout --timeout 2`（超时隔离）。

### 2.5 `iterate`：教师反馈审查与候选产物生成（及门禁 / 激活 / 回滚）

先基于公开集拆分不重叠的修复集与保护集并生成合成反馈包：

```bash
$PY scripts/prepare_iteration_sets.py \
  --inputs "$DATA_ROOT/03_公开开发集/inputs/audit_inputs.jsonl" \
  --references "$DATA_ROOT/03_公开开发集/references/audit_gold.jsonl" \
  --predictions ./out_verify/predictions.jsonl \
  --baseline ./baseline \
  --out ./out_verify/iteration
```

执行 `iterate`（外部报告输出，不破坏候选目录自身 `path_digest`）：

```bash
$PY cli.py iterate \
  --base ./baseline \
  --feedback ./out_verify/iteration/feedback.json \
  --input ./out_verify/iteration/repair_inputs.jsonl \
  --out ./out_verify/iteration/candidate \
  --report ./out_verify/iteration/iteration_report_external.json
```

（可选）执行保护集门禁校验、候选激活与回滚：

```bash
$PY cli.py gate \
  --repair-inputs ./out_verify/iteration/repair_inputs.jsonl \
  --protected-inputs ./out_verify/iteration/protected_inputs.jsonl \
  --repair-references ./out_verify/iteration/repair_refs.jsonl \
  --protected-references ./out_verify/iteration/protected_refs.jsonl \
  --baseline-repair-outputs ./out_verify/iteration/baseline_repair_preds.jsonl \
  --candidate-repair-outputs ./out_verify/iteration/candidate_repair_preds.jsonl \
  --baseline-protected-outputs ./out_verify/iteration/baseline_protected_preds.jsonl \
  --candidate-protected-outputs ./out_verify/iteration/candidate_protected_preds.jsonl \
  --baseline-dir ./baseline \
  --candidate-dir ./out_verify/iteration/candidate \
  --out ./out_verify/gate_report.json

# 激活候选 & 回滚基线
$PY cli.py activate --base ./baseline --candidate ./out_verify/iteration/candidate --gate-report ./out_verify/gate_report.json --pointer ./out_verify/active_artifact.json
$PY cli.py rollback --pointer ./out_verify/active_artifact.json
```

### 2.6 官方目录哈希核验

```bash
$PY "$DATA_ROOT/02_协议与评分/校验工具/artifact_hash.py" ./baseline
# 或使用内置入口：
$PY cli.py hash --path ./baseline
```

---

## 3. 本地 Web 工作台启动方式

支持以下两种等价方式启动本地工作台（`127.0.0.1:8765`）：

```bash
# 方式一：通过 run.sh 启动
bash ./run.sh workbench --host 127.0.0.1 --port 8765 --db ./workbench_data/workbench.db

# 方式二：通过虚拟环境 Python 直接启动
.venv/bin/python cli.py workbench --host 127.0.0.1 --port 8765 --db ./workbench_data/workbench.db
```

若 `code_package/` 置于资料包外部独立运行，可通过命令行参数显式指定规则与公开集路径：

```bash
.venv/bin/python cli.py workbench \
  --host 127.0.0.1 --port 8765 \
  --db ./workbench_data/workbench.db \
  --rules-file /path/to/进阶规则60条.jsonl \
  --b001-dir /path/to/01_规则包 \
  --public-inputs /path/to/03_公开开发集/inputs \
  --public-refs /path/to/03_公开开发集/references/audit_gold.jsonl
```

启动后在浏览器访问：**`http://127.0.0.1:8765/`**

---

## 4. 目录结构与关键证据文件索引

### 4.1 目录结构

```text
code_package/
├── README.md                  # 本说明文档
├── requirements.txt           # 锁定依赖清单（含 rapidocr==3.10.1）
├── config.json                # 构建与插件超时配置
├── run.sh                     # 统一 CLI/工作台启动脚本（可执行）
├── cli.py                     # 协议 1.3.1 五命令与门禁/工作台 CLI 入口
├── path_resolve.py            # 外部数据/校验器路径解析与 CLI 参数适配
├── build_lib.py               # 规则校验、去重、SOP/Policy 生成与产物清单构建
├── annotate_lib.py            # 证据字段抽取与几何矩阵标注
├── iterate_lib.py             # 反馈建议审查与候选产物安全克隆
├── gate_lib.py                # 修复集/保护集回归门禁
├── plugin_runner.py           # 评估插件子进程文件沙箱与 SHA-256 只读校验
├── workbench_db.py            # 工作台 SQLite 持久化层
├── workbench_server.py        # 工作台 HTTP 服务与 REST API
├── workbench_ui.html          # 工作台前端单页应用（五视图 + 证据 Canvas 高亮）
├── engine/                    # 共享审核推理与取证引擎（RapidOCR + 几何算子）
├── plugins/                   # 评估插件（conclusion / evidence / crash_demo / timeout_demo）
├── official/                  # 内置官方校验工具核心模块副本（独立运行兜底）
├── scripts/                   # 迭代集拆分与工作台自动化验收脚本（P-TASK / P-UX）
├── baseline/                  # 冻结基线产物（含 B001 3.0/3.1、R001–R060 SOP/Policy/台账、artifact_manifest.json）
├── workbench_data/            # 预加载工作台 SQLite（60 条进阶规则、60 条构建状态与 5 组可对比推理运行）
├── 结果/                      # 精选核心实测 JSON（10 份）与 candidate_v3 公开集 64 条推理产物
└── 验收/workbench/            # 精选工作台五视图实测截图（5 张）
```

> 说明：`baseline/` 为原样冻结产物（官方 `path_digest`：`65d3252d03dbfdf10bd1aaacb3dd38e61a0ffeaf0407099b7c67ef8372dcd705`），未做字节改动以确保校验哈希与历史验收报告完全一致；运行时不会读取其中的构建历史路径字段。

### 4.2 关键验收 JSON 索引（`结果/`）

| 文件名 | 对应验收环节 | 核心实测结论摘要 |
| --- | --- | --- |
| `结果/validation.json` | 公开集 64 条推理质量 | `issues=0`，`missing_ids=0`，`accuracy(A)=1.0`，`U=1.0`，`quality(Q)=1.0` |
| `结果/annotation_validation.json` | 公开标注样例（3 目标） | `issues=[]`，`missing=[]`，`score7=7.0`（满分 7/7） |
| `结果/plugin_conclusion_report.json` | `conclusion` 评估插件 | 独立沙箱计算 `A/U/Q=1.0`，输入文件 SHA-256 前后一致 |
| `结果/plugin_evidence_report.json` | `evidence` 评估插件 | 引用合法性校验 + 原图 OCR 独立重读事实验证 |
| `结果/isolation_summary.json` | 插件故障与超时隔离 | 覆盖 `crash_plugin`（`plugin_failed`）与 `timeout_plugin`（`plugin_timeout`），原始文件与正常插件不受影响 |
| `结果/iteration_report_external.json` | `iterate` 反馈审查与候选生成 | 外部报告输出，规避候选目录哈希自引用，正确采纳/拒绝建议并留存原文依据 |
| `结果/gate_report.json` | 正向候选门禁核验 | 修复集与保护集零重叠，保护集无新增错误，`promotion_eligible=true` |
| `结果/gate_reject_report.json` | 保护集回归拦截反例 | 修改基线阈值触发保护集回归，`promotion_eligible=false` 拒绝激活 |
| `结果/review_proposal_matrix.json` | 教师建议分类审查矩阵 | 多类正确/错误/缺口建议审查判定与原文片段提取矩阵 |
| `结果/ptask_16_report.json` | 工作台 `P-TASK-01..16` 与 `P-UX-01..04` | 共 21 项检查全部通过（`passed_count=21 / total=21`） |
| `结果/candidate_v3_public64_preds.jsonl` | 候选产物公开集 64 条推理结果 | `candidate_v3` 对 `audit_inputs.jsonl` 的全量 64 条预测，供工作台对比对照 |
| `workbench_data/workbench.db` | 工作台预加载默认库 | 预置 60 条进阶规则、构建台账及 `baseline_protected`/`candidate_bad_protected`、`baseline_public64`/`candidate_v3_public64` 成对运行 |

### 4.3 工作台分视图实测截图索引（`验收/workbench/`）

| 截图路径 | 对应工作台视图 |
| --- | --- |
| `验收/workbench/view_rules.png` | 规则管理视图（60 条进阶规则 + 可选 B001 导入、去重与原文追溯） |
| `验收/workbench/view_builds.png` | 构建状态视图（单条/60 条批量构建、中断续跑与失败幂等重试） |
| `验收/workbench/view_evidence.png` | 审核证据视图（`P-UX-02` 五项解释与原图 `bbox` 高亮定位） |
| `验收/workbench/view_compare.png` | 版本比较视图（基线/候选对比、活动指针、激活、回滚与导出） |
| `验收/workbench/view_plugins.png` | 插件配置视图（插件启停开关、调用次数、异常恢复指引与隔离报告） |
