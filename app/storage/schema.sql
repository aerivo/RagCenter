CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS knowledge_bases (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    description TEXT NOT NULL DEFAULT '',
    access_mode TEXT NOT NULL DEFAULT 'public' CHECK (access_mode IN ('public', 'private')),
    owner_id TEXT CHECK (owner_id IS NULL OR length(trim(owner_id)) > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 兼容已存在的旧版 knowledge_bases 表：按需幂等补齐新增列
ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS access_mode TEXT NOT NULL DEFAULT 'public' CHECK (access_mode IN ('public', 'private'));
ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS owner_id TEXT CHECK (owner_id IS NULL OR length(trim(owner_id)) > 0);
CREATE INDEX IF NOT EXISTS idx_knowledge_bases_access_mode ON knowledge_bases(access_mode);

CREATE TABLE IF NOT EXISTS knowledge_base_permissions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    knowledge_base_id BIGINT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL CHECK (length(trim(user_id)) > 0),
    role TEXT NOT NULL CHECK (role IN ('viewer', 'editor', 'owner')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (knowledge_base_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_kb_permissions_user_id ON knowledge_base_permissions(user_id);

CREATE TABLE IF NOT EXISTS documents (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    knowledge_base_id BIGINT NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    filename TEXT NOT NULL CHECK (length(trim(filename)) > 0),
    source_uri TEXT,
    media_type TEXT,
    size_bytes BIGINT CHECK (size_bytes >= 0),
    content TEXT,
    blocks JSONB CHECK (blocks IS NULL OR jsonb_typeof(blocks) = 'array'),
    access_mode TEXT NOT NULL DEFAULT 'public' CHECK (access_mode IN ('public', 'feishu_acl')),
    external_doc_token TEXT,
    external_doc_type TEXT,
    wiki_node_token TEXT,
    wiki_space_id TEXT,
    revision_id INTEGER CHECK (revision_id >= 0),
    content_version BIGINT NOT NULL DEFAULT 1 CHECK (content_version >= 1),
    index_status TEXT NOT NULL DEFAULT 'pending' CHECK (index_status IN ('pending', 'indexing', 'ready', 'failed')),
    indexed_version BIGINT CHECK (indexed_version IS NULL OR indexed_version >= 1),
    index_error TEXT,
    indexed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 兼容已存在的旧版 documents 表：按需幂等补齐新增列
ALTER TABLE documents ADD COLUMN IF NOT EXISTS content TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS blocks JSONB CHECK (blocks IS NULL OR jsonb_typeof(blocks) = 'array');
ALTER TABLE documents ADD COLUMN IF NOT EXISTS access_mode TEXT NOT NULL DEFAULT 'public' CHECK (access_mode IN ('public', 'feishu_acl'));
ALTER TABLE documents ADD COLUMN IF NOT EXISTS external_doc_token TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS external_doc_type TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS wiki_node_token TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS wiki_space_id TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS revision_id INTEGER CHECK (revision_id >= 0);
ALTER TABLE documents ADD COLUMN IF NOT EXISTS content_version BIGINT NOT NULL DEFAULT 1 CHECK (content_version >= 1);
ALTER TABLE documents ADD COLUMN IF NOT EXISTS index_status TEXT NOT NULL DEFAULT 'pending' CHECK (index_status IN ('pending', 'indexing', 'ready', 'failed'));
ALTER TABLE documents ADD COLUMN IF NOT EXISTS indexed_version BIGINT CHECK (indexed_version IS NULL OR indexed_version >= 1);
ALTER TABLE documents ADD COLUMN IF NOT EXISTS index_error TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS indexed_at TIMESTAMPTZ;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP;

CREATE INDEX IF NOT EXISTS idx_documents_knowledge_base ON documents(knowledge_base_id);
CREATE INDEX IF NOT EXISTS idx_documents_kb_access_mode ON documents(knowledge_base_id, access_mode);
CREATE INDEX IF NOT EXISTS idx_documents_index_status ON documents(index_status);
CREATE INDEX IF NOT EXISTS idx_documents_kb_external_token
    ON documents(knowledge_base_id, external_doc_token)
    WHERE external_doc_token IS NOT NULL;

CREATE TABLE IF NOT EXISTS chunks (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
    content TEXT NOT NULL CHECK (length(content) > 0),
    embedding vector({dimensions}) CHECK (vector_norm(embedding) > 0),
    bm25_tf JSONB NOT NULL,
    bm25_length INTEGER NOT NULL,
    UNIQUE (document_id, chunk_index)
);

-- 旧表先添加可空列，Storage.initialize 在同一事务中回填后再加非空约束。
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS bm25_tf JSONB;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS bm25_length INTEGER;
