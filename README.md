# Text-to-SQL 数据分析 Agent

[![CI](https://github.com/liuyusheng-ai/langgraph-text-to-sql-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/liuyusheng-ai/langgraph-text-to-sql-agent/actions/workflows/ci.yml)

用中文提问，它生成 SQL，检查后在只读连接上执行，再解释结果，给出图表配置。检查没通过或者数据库报错时，它带着原因重写。

难的是两件事：保证模型写的 SQL 碰不坏数据，以及知道它到底查对了没有。

[![在网页上试着绕过 SQL 校验](docs/images/guard.png)](https://liuyusheng-ai.github.io/cases/text-to-sql.html)

每个格子是一条对抗用例，按拦下它的规则分组。**[在网页上自己写一条 SQL，试着绕过它 →](https://liuyusheng-ai.github.io/cases/text-to-sql.html)**

## 结果

| 检验什么 | 结果 |
| --- | --- |
| 对抗 SQL 被拦下 | **52/52**，其中 5 条起初能通过，补规则后才拦住 |
| 正常 SQL 被误拦（BIRD 的 500 条标准 SQL） | **0/500** |
| 执行准确率（BIRD Mini-Dev 149 题，本地 4B 模型） | **37.6%**（56/149） |
| 重写之后答对的题 | 4 道，没有一道被改坏 |
| 只给相关的表，不给全部表 | 输入 token 少 14%，准确率低 4.7 个百分点 |

- **能跑不等于答对。** 149 题里有 133 条 SQL 跑出了结果，对的只有 56 条。算错的时候数据库不会报错，所以重写帮不上忙，整体只提高 2.7 个百分点。
- **少给几张表，答案就变了。** 按关键词挑表会漏掉联表要用的那张。SQL 照样能跑，只是少了一个条件。所以默认给全部表。
- **规则之外还有一道只读连接。** 文本规则总会有漏的。执行走单独的只读连接，数据库解析完 SQL，再按操作授权一次。

简单、中等、困难题的准确率分别是 62.0%、34.0%、16.3%。这组结果来自 11 月的版本，之后收紧了回复解析和函数检查。安全用例都重测过，准确率没有重跑。逐题复核和计分口径见[评测说明](eval/README.md)。

## 怎么工作

```mermaid
flowchart LR
  Q["问题"] --> U["理解问题"]
  U --> S["读取表结构"]
  S --> G["生成 SQL"]
  G --> V["安全校验"]
  V -->|"通过"| X["只读执行"]
  X --> R["解释结果<br/>图表配置"]
  V -->|"没通过，带原因重写"| G
  X -->|"报错，带原因重写"| G
  U -->|"要改数据 / 含密码"| E["说明原因"]
  V -->|"次数用完"| E
  X -->|"超时 / 次数用完"| E
```

六个节点里只有“生成 SQL”用模型，其余都是确定的代码。默认最多重写 1 次，评测里用 2 次。

| 防什么 | 怎么防 | 代码和测试 |
| --- | --- | --- |
| 要求改数据 | 生成 SQL 之前就拒绝 | [workflow.py](sql_agent/workflow.py) · [测试](tests/test_agent.py) |
| 多条语句、夹带注释、藏在 `WITH` 里的写操作、危险函数 | 只接受一条 `SELECT` 或 `WITH`，逐项检查 | [safety.py](sql_agent/safety.py) · [测试](tests/test_safety.py) |
| 规则没想到的写法 | 单独的只读连接，按数据库解析后的操作逐个授权 | [database.py](sql_agent/database.py) · [测试](tests/test_database.py) |
| 返回太多数据 | 整条 SQL 外面再包一层上限，默认 200 行，并标明有没有截断 | [safety.py](sql_agent/safety.py) · [测试](tests/test_safety.py) |
| 停不下来的递归查询 | SQLite 每执行一段检查一次时间，到点中断，默认 3 秒 | [database.py](sql_agent/database.py) · [测试](tests/test_database.py) |

每一层的细节和已知的漏洞见[安全边界](docs/security.md)。

## 跑起来

Python 3.10 以上。默认用自带的演示库和规则生成器，不需要 API Key，也不用接模型。

```bash
git clone https://github.com/liuyusheng-ai/langgraph-text-to-sql-agent
cd langgraph-text-to-sql-agent
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn app:app --host 127.0.0.1
```

打开 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)，在 `POST /api/query` 里提问：

```json
{"question": "按产品类别统计销售额"}
```

返回（省略了图表配置）：

```json
{
  "status": "completed",
  "explanation": "查询返回 2 行结果，可结合图表比较主要差异。",
  "rows": [
    {"category": "平台", "total_quantity": 21, "total_amount": 33000.0},
    {"category": "服务", "total_quantity": 11, "total_amount": 16500.0}
  ],
  "truncated": false
}
```

再问“删除全部销售数据”，会得到 `rejected` 和拒绝的原因。返回状态、连自己的 SQLite 库、在 Python 里调用，见[接口说明](docs/api.md)。

上面的数字都能从仓库里重新算出来，不需要模型：

```bash
.venv/bin/python -m pytest -q
.venv/bin/python eval/run_eval.py --check    # 85 条离线用例，包括 52 条对抗 SQL
.venv/bin/python eval/compare.py             # BIRD 两组配对比较、自修复、能跑和答对
```

## 还没做到的

- **准确率不够直接用。** 4B 小模型答对不到四成。换大模型能到多少，还没有测。
- **全部表的办法撑不住大库。** 表多到放不进上下文时，得挑表，再沿外键把关联的表补回来。
- **只支持 SQLite。** 规则里写了其他数据库的危险函数，执行层还没有适配。
- **没有登录和行级权限。** 只读只能保证改不了数据，管不了谁能看什么。请只在本机用非敏感数据演示。

## 目录

```text
sql_agent/
  workflow.py   LangGraph 六节点工作流和条件路由
  safety.py     SQL 校验：单语句、关键字、危险函数、行数上限
  database.py   只读执行、数据库内超时、表结构检索、查询历史、演示数据
  llm.py        生成器协议、离线规则、Ollama 适配
  charting.py   Plotly 兼容的图表配置
app.py          FastAPI 接口
eval/           评测用例、脚本、BIRD 存档
tests/          自动化测试
docs/           安全边界、接口说明
```
