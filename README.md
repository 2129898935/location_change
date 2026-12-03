# 课题一：行政区划变更监控与生产变更单闭环

面向地图数据生产团队的行政区划变更自动化监控、结构化抽取、现网代码校验与人工复核导出系统。

## 快速开始（正式编码前准备）

### 1. 激活虚拟环境并安装依赖
在项目根目录 `D:\Python\PythonProject\1.location_change` 下执行：

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. 配置硅基流动 API Key
复制环境变量模板并填入你的硅基流动 `API Key`：

```powershell
Copy-Item .env.example .env
```

编辑 `.env` 中的 `LLM_API_KEY`（默认使用硅基流动 `https://api.siliconflow.cn/v1` 与 `Qwen/Qwen3-32B`，且已关闭思考模式以节省 Token）。

### 3. 验证大模型 API 连通性
```powershell
python scripts/check_llm.py
```

看到 `[OK] API 连通成功` 即表示模型接口就绪。

## 目录结构

- `config/`：信源注册表、关键词漏斗规则、群通知配置（改配置无需改代码）
- `data/reference/`：现网行政区划底表、12 位标准区划代码表、生产变更单模板
- `data/snapshots/`：原始网页 HTML 与红头 PDF/图片附件不可变快照
- `data/eval/`：历史公告回放评测集
- `data/exports/`：人工审核通过后导出的标准生产变更单
- `db/`：SQLite 数据库（生产可无缝切换 PostgreSQL）
- `src/`：核心业务代码（`crawler` / `parser` / `extractor` / `validator` / `notifier` / `ui`）
- `scripts/`：巡检入口、评测入口与连通性测试脚本
