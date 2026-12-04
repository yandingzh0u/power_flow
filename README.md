# 主配微电网分区解耦与并行潮流计算平台

面向主网–配网–微网联合系统的全交流分区并行牛顿–舒尔（Newton–Schur）潮流计算与分层可视化系统。

- 默认算法：**加权分区 + 并行 Newton–Schur**（Tinney-2 最小度符号消元 + Numba OpenMP 原生多线程 + 预计算 CSC 协调器 + 非单调 L2-Armijo 阻尼 + 相对主元保护与全局 LU 回退），支持与普通牛顿法、阻尼牛顿法、解耦启动加牛顿法逐位对照。
- 跨核动态并发：自动根据进程 CPU 亲和性在 4 核笔记本至 24+ 核工作站之间自适应选择最优线程数，支持 `GMSS_WORKERS` 与 `GMSS_PARTITION_TARGET` 显式覆盖。
- 阻抗基准设置：默认将 T 卡 R/X 按用户指定的 100 MVA 基准换算至系统基准，L 卡使用文件声明的系统基准；原始数据文件字节只读不改写，过载结果不截断。

## 快速启动

已验证环境：Python 3.11（`requirements.txt`）。

```bash
python -m pip install -r requirements.txt
python start_api.py
```

本机 Conda 环境可直接运行：

```bash
/home/y/miniconda3/envs/powerflow/bin/python start_api.py
```

打开 <http://127.0.0.1:4173/> 即可使用：
- 点击 **“选择数据文件夹”** 上传 `datasets/shijiazhuang/`（可切换 13:00 / 20:00 两个断面）；
- 点击 **“上传压缩包”** 上传 `datasets/f1_100k/F1_220kV_400V_100k.zip`（101,632 母线十万节点分层算例）。

## 目录结构

```text
datasets/              全部算例数据集（统一归口）
  shijiazhuang/        石家庄 13 点（2,145 母线）与 20 点（2,146 母线）原始数据集（含 6 微网及配套 XLS）
  f1_100k/             F-1 十万节点算例（101,632 母线 / 64 微网 / 592 低压台区，含 .dat 与上传用 .zip）
gmss/                  核心求解器、加权分区、分层拓扑、任务队列与 HTTP/SSE 服务（含 assets/ 布局与微网模板）
web_sjz/               前端交互界面（HTML / CSS / JS，含十万节点分层总览与台区下钻）
tools/                 命令行求解、性能基准、HTTP 并发压测、十万节点生成与 7 项验收脚本
tests/                 59 项全量回归测试（含 fixtures/ 原始 SHA-256 校验基线）
start_api.py           Web 与 API 一体化启动入口
runtime/               运行时上传与结果目录（不纳入 Git，启动后按需自动生成）
```

## 常用命令

```bash
# 运行全部 59 项回归测试
python -m unittest discover -s tests -v

# F-1 十万节点 7 项官方验收校核
python tools/verify_hierarchical_case.py datasets/f1_100k/F1_220kV_400V_100k.dat --out-dir runtime/f1_check

# 命令行导出断面潮流 CSV/JSON
python tools/run_raw_dat_powerflow.py --algorithm partitioned-nr

# 性能基准对照
python tools/benchmark_partitioned.py --pipeline raw --repeats 10

# HTTP 并发压测（需先启动 start_api.py）
python tools/stress_http.py --jobs 4 --subscribers 2
```

## 核心接口

- `GET /api/datasets`：已上传数据集列表与可用算法（启动为空白待上传状态，无内置预设）。
- `POST /api/datasets/import` / `POST /api/datasets/import-archive`：按文件夹或 ZIP/TAR 压缩包导入数据集（原字节保存至 `runtime/uploads/`）。
- `POST /api/runs`：提交潮流计算任务（`dataset_id`、`snapshot_id`、`algorithm`）。
- `GET /api/runs/{id}/events`：SSE 实时逐轮日志、收敛残差、分区耗时与电压状态流。
- `GET /api/runs/{id}/result` & `GET /api/runs/{id}/trace`：完整潮流结果与结构化遥测日志。
