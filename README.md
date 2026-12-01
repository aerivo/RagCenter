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

服务启动时启用 `vector` 扩展并创建三张表。若应用账号只有建表权限，请由管理员先在目标库执行 `CREATE EXTENSION IF NOT EXISTS vector;`。

`RAGCENTER_EMBEDDING_DIM` 默认 1536，首次建表前请设为嵌入模型的输出维度。已有表的维度在启动时会被校验。更换模型时需要重新生成文档向量，更改维度还需要迁移该列和索引。维度在 1 至 2000 时会创建余弦距离 HNSW 索引，2001 至 16000 维使用精确检索。

| 表 | 存储内容 | 关联 |
| --- | --- | --- |
| `knowledge_bases` | 知识库名称、描述、创建时间 | 每个知识库可包含多篇文档 |
| `documents` | 原始文件名、来源路径或 URI、媒体类型、字节数、创建时间 | `knowledge_base_id` 指向所属知识库 |
| `chunks` | 分块正文、从 0 开始的块序号、可选的 `embedding` 向量 | `document_id` 指向原始文档，同一文档内序号唯一 |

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
