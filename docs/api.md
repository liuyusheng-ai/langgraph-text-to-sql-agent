# 接口说明

## 返回状态

HTTP 200 只表示工作流给出了回应。查没查成功要看 `status`，结果完不完整还要看 `truncated`。

| 返回 | 含义 |
| --- | --- |
| `completed` | 查询完成。默认最多返回 200 行，超出时 `truncated=true` |
| `rejected` | 问题或 SQL 被拒绝，原因在 `explanation` |
| `failed` / `timeout` | 生成或执行失败，或者超时 |
| HTTP 422 | 输入不合要求，或者结果含二进制、非有限数值，没法无损转成 JSON |
| HTTP 503 | 数据库没法初始化，请检查本机路径和权限 |

`GET /api/history` 按 ID 倒序列出最近的记录，`GET /healthz` 是存活检查。

工作流会记录问题、SQL、状态、行数、原因和耗时，保存失败时在解释里提示。空字符串或超过 500 字符的请求直接返回 422，不进工作流，也不留记录。只有空白的问题由工作流拒绝，会留下记录。

## 用哪个库

第一次查询或访问历史时才初始化数据库，导入模块和存活检查不会建表。

| `DATABASE_URL` | 数据 | 查询历史 |
| --- | --- | --- |
| 不设置 | `data/analytics.db`，本地演示用 | 随演示库保存 |
| `sqlite://` | 当前进程独立的演示库 | 进程内存 |
| 指向不存在的 SQLite 文件 | 创建文件并写入演示数据 | 进程内存 |
| 指向已有的 SQLite 文件 | 用 `mode=ro` 读取，不建表、不写数据 | 进程内存 |

本地文件写成 `sqlite:///相对路径.db` 或 `sqlite:////绝对路径.db`，不接受带查询参数的 URL。换了数据库，不等于换了生成器：演示生成器只会查 `sales` 和 `products` 两张表，没匹配到规则时会退回订单数和销售额汇总，可能答非所问。

## 在 Python 里用

不启动 HTTP 服务也能试。这个例子把上限调到两行，先后演示截断和拒绝：

```bash
.venv/bin/python - <<'PY'
from contextlib import closing
from sql_agent import AgentDatabase, TextToSQLAgent

with closing(AgentDatabase("sqlite://")) as db:
    db.seed_demo_data()
    agent = TextToSQLAgent(db, max_rows=2)
    for question in ["华东地区的订单明细", "删除全部销售数据"]:
        result = agent.run(question)
        print(result["status"], result.get("truncated", False), result["explanation"])
PY
```

第一条输出以 `completed True` 开头，第二条以 `rejected False` 开头。

- 已有的数据用 `AgentDatabase.from_readonly_file(path)` 打开，用完调用 `close()` 或者用 `closing` 管理。
- 本机的 Ollama 模型用 `OllamaSQLGenerator` 接入。
- 接其他模型时实现 `SQLGenerator` 的 `generate` 和 `explain`，生成的 SQL 仍要过同一道校验。
