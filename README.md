# RagCenter

## 数据存储层

`app/storage/` 使用 PostgreSQL 存储知识库、文档、分块和 BM25 词频，使用 pgvector 存储分块向量。检索支持向量、BM25 和 RRF 混合召回，三种模式都可以启用模型重排。

### 启动配置

准备一个已安装 pgvector 0.8 或更高版本的 PostgreSQL 数据库。本地地址示例使用端口 5432，请替换连接串中的用户名、密码和数据库名。

```sh
.venv/bin/python -m pip install -r requirements.txt
export RAGCENTER_DATABASE_URL='postgresql://USER:PASSWORD@127.0.0.1:5432/ragcenter'
export RAGCENTER_EMBEDDING_DIM=1536
./start.sh
```

服务启动时启用 `vector` 扩展并创建四张表。若应用账号只有建表权限，请由管理员先在目标库执行 `CREATE EXTENSION IF NOT EXISTS vector;`。

`RAGCENTER_EMBEDDING_DIM` 默认 1536，首次建表前请设为嵌入模型的输出维度。已有表的维度在启动时会被校验。更换模型时需要重新生成文档向量，更改维度还需要迁移该列和索引。维度在 1 至 2000 时会创建余弦距离 HNSW 索引，2001 至 16000 维使用精确检索。

| 表 | 存储内容 | 关联 |
| --- | --- | --- |
| `knowledge_bases` | 知识库名称、描述、访问模式（`public` / `private`）、创建者 `owner_id`、创建时间 | 每个知识库可包含多篇文档与成员权限 |
| `knowledge_base_permissions` | 知识库成员权限记录（`user_id`、`role`: `viewer` / `editor` / `owner`） | `knowledge_base_id` 指向所属知识库，同一知识库内 `user_id` 唯一 |
| `documents` | 原始文件名、来源路径或 URI、媒体类型、字节数、规范化 Markdown 原文 (`content`)、轻量结构块 (`blocks` JSONB)、访问控制模式 (`access_mode`)、飞书文档定位/版本信息、内容版本号 (`content_version`) 与异步索引状态 (`index_status` / `indexed_version` / `index_error` / `indexed_at`) | `knowledge_base_id` 指向所属知识库 |
| `chunks` | 分块正文、从 0 开始的块序号、可选的 `embedding` 向量、词频 `bm25_tf`（JSONB + GIN）和词项总数 `bm25_length` | `document_id` 指向原始文档，同一文档内序号唯一 |

**从旧版本升级**时，请一起升级 API 和 Worker，并在启动新版本前停止旧版本写入。首次启动会在一个事务内分批从已有分块正文计算词频并创建 GIN 索引，保留分块 ID 和向量，无需重新上传或调用 Embedding。迁移期间 `chunks` 表会被锁定，大库请预留维护时间。

## 异步切块与向量化（Celery + Redis）

文档上传后，API 服务先在 PostgreSQL 事务中写入原文与结构块，提交后再通过 Redis Broker 投递轻量任务 `(document_id, content_version)` 到 Celery Worker。Worker 读取原文、按结构切块并调用 `DoubaoEmbeddingProvider` 批量向量化。写入时在行锁内核对版本，原子替换分块、词频和向量。

默认同时构建两类索引。如果只需要关键词检索，可设置 `RAGCENTER_INDEX_BM25_ONLY=true` 并重启 Worker，允许没有 Embedding 模型时生成分块。**在此模式下重建文档会用无向量分块替换该文档的旧分块**。恢复向量检索时需关闭此选项、配置模型、重启 Worker 并对这些文档调用 `reindex`。仅查询 BM25 时无需切换 Worker 配置。

### 一键启动

确保 `.env` 中已配置 PostgreSQL、Redis（`RAGCENTER_REDIS_URL` 或 `CELERY_BROKER_URL`）及豆包 Embedding 配置，直接执行 `./start.sh` 即可自动拉起本地 Docker（Colima + PostgreSQL + Redis）、Celery Worker 与 FastAPI API 服务：

```sh
./start.sh
```

也支持按需只启动部分组件：

```sh
./start.sh infra   # 仅启动 PostgreSQL 与 Redis 容器
./start.sh api     # 仅启动基础设施与 API 服务
./start.sh worker  # 仅启动基础设施与 Celery Worker
```

直连远程数据库/Redis 时可通过 `RAGCENTER_SKIP_DOCKER=1 ./start.sh` 跳过本地 Docker 检测。Worker 默认使用线程池模式（`--pool=threads --concurrency=4`）消费 `ragcenter.indexing` 队列；水平扩展时多实例执行 `./start.sh worker` 即可。

### 双层鉴权与检索（`app/authz/`）

服务通过独立鉴权模块 `app/authz/` 实现两层访问控制：

1. **知识库级鉴权（KB-level ACL）**：支持通过飞书 `X-Feishu-User-Access-Token`（优先调用飞书 `authen.v1.user_info.get` 换取 `open_id` 并缓存）或请求头 `X-User-Id` 识别用户身份；`private` 知识库按 `viewer`（读/检索）、`editor`（读写）、`owner`（读写与成员权限管理）控制访问。
2. **文档级鉴权（Document-level ACL）**：`public` 文档默认可读；`feishu_acl` 文档在入库前与检索召回后均通过飞书 `drive.v1.permission_member.auth` 实时校验读权限（带 TTL 缓存，严格 Fail-Closed）。

### 相关接口

- `POST /api/v1/knowledge-bases/create`：创建知识库（支持 `access_mode`: `public` / `private`，私有知识库自动将创建者设为 `owner`）
- `GET /api/v1/knowledge-bases`：查询当前用户可见的知识库列表（含 `document_count` 与 `my_role`）
- `GET /api/v1/knowledge-bases/{knowledge_base_id}`：查询单个知识库详情与文档数量
- `PUT /api/v1/knowledge-bases/{knowledge_base_id}`：更新知识库名称、描述或访问模式（私有/有主库仅 `owner` 可操作）
- `DELETE /api/v1/knowledge-bases/{knowledge_base_id}`：删除知识库并级联清理下属文档、分块与权限记录
- `PUT /api/v1/knowledge-bases/{knowledge_base_id}/permissions`：授予或变更知识库成员角色（仅 `owner` 可操作）
- `GET /api/v1/knowledge-bases/{knowledge_base_id}/permissions`：查看知识库成员权限列表（仅 `owner` 可操作）
- `DELETE /api/v1/knowledge-bases/{knowledge_base_id}/permissions/{user_id}`：撤销成员权限（仅 `owner` 可操作，禁止移除最后一个 `owner`）
- `POST /api/v1/documents/upload`：校验 KB 写权限与飞书文档读权限后解析 `/docx/` 或 `/wiki/` 文档入库，并自动投递异步索引任务
- `GET /api/v1/documents`：按知识库分页查询当前用户可见的文档列表（支持 `index_status` 筛选，含文档级 ACL 过滤与 `chunk_count`）
- `GET /api/v1/documents/{document_id}`：查询文档元数据、分块数量（`chunk_count`）及索引状态（`pending` / `indexing` / `ready` / `failed`）
- `DELETE /api/v1/documents/{document_id}`：删除文档并级联清理下属分块（需 KB 写权限）
- `GET /api/v1/documents/{document_id}/chunks`：分页查询单篇文档的分块正文与向量化状态（需 KB 读权限与文档级读权限）
- `POST /api/v1/documents/{document_id}/reindex`：手动触发异步重新切块与向量化（递增 `content_version` 自动淘汰旧的在途任务）
- `POST /api/v1/rag/retrieve`：按知识库执行向量、BM25 或 RRF 混合检索，支持 `mode`、`rerank`、`top_k`、`score_threshold`、知识库级鉴权及飞书文档级 ACL 过滤

### BM25 关键词检索

请求中指定 `"mode": "bm25"` 即可检索已入库的分块（包括没有向量的分块），查询不调用 Embedding。省略 `mode` 时仍走 `dense` 向量检索。

```sh
curl http://127.0.0.1:8000/api/v1/rag/retrieve \
  -H 'Content-Type: application/json' \
  -d '{"knowledge_base_id":1,"query":"双列广告曝光 ARPU EXP-42_v2","mode":"bm25","top_k":5}'
```

返回的 `data.mode` 标明本次召回方式。所有模式都校验知识库读权限、执行召回和阈值过滤，再按文档 ACL 过滤，最后可选重排并返回最多 `top_k` 个分块。只有公开文档可查时，词频统计与召回都限定在本知识库的公开文档。

| 模式 | `score` 与 `score_threshold` | `distance` |
| --- | --- | --- |
| `dense`（默认） | 余弦相似度，下限为 0，阈值范围为 0 到 1 | 余弦距离 |
| `bm25` | BM25 原始得分，可大于 1，阈值允许任意非负有限数 | `null` |
| `hybrid` | RRF 融合分，阈值范围为 0 到 2/61（约 0.03279） | `null` |

切换召回模式时，建议先省略 `score_threshold`，根据实际查询的分数分布单独设定阈值。不同模式的分数不能直接比较。

- **分词**采用 Unicode NFKC 规范化与大小写折叠。连续中文按相邻双字匹配，例如“广告曝光”拆成“广告”“告曝”“曝光”，也支持单字查询。英文和数字按词匹配，保留 `EXP-42_v2` 这类编号中的连字符和下划线。
- **排序**以分块为单位，采用 BM25（`k1=1.2`、`b=0.75`）。PostgreSQL 统计目标范围内非空分块的数量和平均长度，按查询词匹配词频并累加得分。重复查询词只计算一次，最多支持 256 个不同词项。仅返回至少命中一个词项的分块，得分相同按分块 ID 升序排列。

### RRF 混合检索

设置 `"mode":"hybrid"` 同时使用向量和 BM25，无需额外的融合模型。混合检索需要已配置的 Embedding 服务。两路查询读取同一数据库快照，各自应用知识库和公开文档过滤条件。

```sh
curl http://127.0.0.1:8000/api/v1/rag/retrieve \
  -H 'Content-Type: application/json' \
  -d '{"knowledge_base_id":1,"query":"消费深度增加带来的广告曝光增长 EXP-42_v2","mode":"hybrid","top_k":5}'
```

RRF 按 `chunk_id` 合并候选。每路命中按从 1 开始的排名贡献 `1 / (60 + rank)`，未命中贡献 0，同分按分块 ID 升序排列。例如向量排第 2、BM25 排第 1 时，融合分为 `1/62 + 1/61`。响应中的 `dense_rank` 和 `bm25_rank` 分别记录两路排名，未命中的一路为 `null`。仅含词频、没有向量的分块仍能通过 BM25 进入结果。

混合检索或启用重排时，每路召回上限为 `min(max(4 * top_k, top_k + 20), 200)`。融合后最多保留相同数量的候选进行阈值与权限过滤。例如 `top_k=5` 时每路最多取 25 条，重排服务最多接收 25 条可读分块。

### 可选模型重排

在 `.env` 中填写完整端点和对应凭据，修改后重启 API 即可，无需重建索引。`RAGCENTER_RERANK_URL` 留空时不初始化重排服务。

#### 豆包 Rerank

直连火山引擎 [VikingDB 知识库重排接口](https://docs.volcengine.com/docs/vector-database-vikingdb/rerank?lang=zh) 时，按[官方 Python 示例](https://docs.volcengine.com/docs/vector_database_vikingdb/Rerank-3?lang=zh) 使用有调用权限的 IAM AK/SK。北京区配置如下，将两项密钥替换为实际值。服务不会读取 Embedding 的方舟密钥来调用重排。

```dotenv
RAGCENTER_RERANK_PROVIDER=doubao
RAGCENTER_RERANK_URL=https://api-knowledgebase.mlp.cn-beijing.volces.com/api/knowledge/service/rerank
RAGCENTER_RERANK_MODEL=doubao-seed-rerank
RAGCENTER_RERANK_REGION=cn-beijing
VOLC_ACCESS_KEY=<Access Key ID>
VOLC_SECRET_KEY=<Secret Access Key>
RAGCENTER_RERANK_API_KEY=
RAGCENTER_RERANK_TIMEOUT=10
```

豆包模式下，模型名和签名地域留空时分别默认使用 `doubao-seed-rerank` 和 `cn-beijing`。请求发送 `rerank_model` 和 `datas`，每项包含 `query` 和 `content`，一次最多 200 项。服务按输入顺序读取 `data.scores`。

使用支持 Bearer 的豆包协议网关时，将 `RAGCENTER_RERANK_URL` 换成网关地址，填写 `RAGCENTER_RERANK_API_KEY`，并将 `VOLC_ACCESS_KEY` 和 `VOLC_SECRET_KEY` 留空。豆包模式下同时配置两种凭据会导致启动失败。

#### 其他兼容服务

原有 [Cohere Rerank v2](https://docs.cohere.com/reference/rerank) 配置仍可使用。`RAGCENTER_RERANK_PROVIDER` 省略或设为 `auto` 时，路径以 `/api/knowledge/service/rerank` 结尾的端点使用豆包协议，其他端点使用 Cohere 协议。自定义路径可通过 `doubao` 或 `cohere` 明确选择协议。

```dotenv
RAGCENTER_RERANK_PROVIDER=cohere
RAGCENTER_RERANK_URL=http://127.0.0.1:8080/v2/rerank
RAGCENTER_RERANK_MODEL=your-rerank-model
RAGCENTER_RERANK_API_KEY=
RAGCENTER_RERANK_TIMEOUT=10
```

Cohere 端点接收 `model`、`query`、`documents` 和 `top_n`，需为每个候选返回包含 `index` 和 `relevance_score` 的 `results` 数组项。可选用独立 Bearer 密钥。

#### 发起检索

默认 `rerank=false`。显式启用后，服务仅将查询和通过权限校验的候选正文发送给配置的重排端点，不传递飞书令牌或文档元数据。请使用允许处理这些文档的端点。

```sh
curl http://127.0.0.1:8000/api/v1/rag/retrieve \
  -H 'Content-Type: application/json' \
  -d '{"knowledge_base_id":1,"query":"双列广告曝光 ARPU","mode":"hybrid","rerank":true,"top_k":5}'
```

- `score` 保留召回分，`score_threshold` 在重排前生效。启用重排时按 `rerank_score` 降序返回，同分保持召回顺序。无可读候选时跳过模型调用。
- 文档正文和来源始终取自本地数据库。缺少所需模型时接口返回 503。上游调用失败、超时、分数无效或数量不匹配时返回 502。仅用 RRF 时可省略 `rerank` 和全部重排配置。

### 写入与检索

路由中可通过 `request.app.state.storage` 获取存储实例。独立脚本也可以直接调用存储层。以下示例使用单位向量演示读写，实际入库和查询时应传入同一嵌入模型生成的向量。

```python
from app.storage import ChunkInput, Storage

storage = Storage()
storage.initialize()
example_vector = [1.0] + [0.0] * (storage.dimensions - 1)
with storage.transaction() as repo:
    kb_id = repo.create_knowledge_base("产品手册")
    doc_id = repo.create_document(kb_id, "入门.md", source_uri="manuals/入门.md")
    repo.replace_chunks(doc_id, [ChunkInput("安装说明", example_vector), "首次配置"])

with storage.transaction() as repo:
    hits = repo.search_chunks(kb_id, example_vector, limit=5)
    print([(row["content"], row["distance"]) for row in hits])
    keywords = repo.search_chunks_bm25(kb_id, "配置", limit=5, only_public=True)
    print([(row["content"], row["score"]) for row in keywords])
```

文本分块可先入库，稍后用 `set_chunk_embedding(chunk_id, embedding)` 补写向量。`search_chunks` 仅返回指定知识库中已有向量的分块，按余弦距离从小到大排序。

同一事务中的操作一起提交，异常退出时一起回滚。重新分块时，`replace_chunks` 原子替换指定文档的所有块，传入空列表可清空。删除文档会级联删除其分块，删除知识库会级联删除其文档及分块。

### 集成测试

将 `RAGCENTER_TEST_DATABASE_URL` 指向具备 pgvector 的测试数据库，然后执行 `.venv/bin/python -m unittest discover -s tests -v`。每个用例会创建并清理自己的 PostgreSQL schema。
