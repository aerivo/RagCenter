# RagCenter

## 数据存储层

`app/storage/` 使用 PostgreSQL 存储知识库、原始文档元数据和分块，使用 pgvector 存储分块向量，并按知识库检索相似内容。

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
| `chunks` | 分块正文、从 0 开始的块序号、可选的 `embedding` 向量 | `document_id` 指向原始文档，同一文档内序号唯一 |

## 异步切块与向量化（Celery + Redis）

文档上传后，API 服务先在 PostgreSQL 事务中完成原文与结构块落库，事务提交后再通过 Redis Broker 投递轻量任务 `(document_id, content_version)` 到 Celery Worker；Worker 读取数据库原文后完成本地结构化切块、调用 `DoubaoEmbeddingProvider` 批量向量化，并在行锁核对版本号一致后原子写入 `chunks` 表。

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
- `POST /api/v1/rag/retrieve`：按知识库执行向量检索，支持 `top_k`、`score_threshold`、知识库级鉴权及飞书文档级 ACL 实时过滤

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
```

文本分块可先入库，稍后用 `set_chunk_embedding(chunk_id, embedding)` 补写向量。`search_chunks` 仅返回指定知识库中已有向量的分块，按余弦距离从小到大排序。

同一事务中的操作一起提交，异常退出时一起回滚。重新分块时，`replace_chunks` 原子替换指定文档的所有块，传入空列表可清空。删除文档会级联删除其分块，删除知识库会级联删除其文档及分块。

### 集成测试

将 `RAGCENTER_TEST_DATABASE_URL` 指向具备 pgvector 的测试数据库，然后执行 `.venv/bin/python -m unittest discover -s tests -v`。每个用例会创建并清理自己的 PostgreSQL schema。
