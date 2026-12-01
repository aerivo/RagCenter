from dataclasses import dataclass
from datetime import datetime

if __package__ and "." in __package__:
    from ..log.log import logger
    from ..storage import Storage
else:
    from log.log import logger
    from storage import Storage


@dataclass(frozen=True)
class KnowledgeBase:
    id: int
    name: str
    description: str
    created_at: datetime


def create_knowledge_base(
    storage: Storage,
    name: str,
    description: str = "",
) -> KnowledgeBase:
    cleaned_name = name.strip()
    if not cleaned_name:
        raise ValueError("知识库名称不能为空")

    with storage.transaction() as repo:
        kb_id = repo.create_knowledge_base(cleaned_name, description)
        row = repo.get_knowledge_base(kb_id)

    if row is None:
        logger.error("knowledge_base_readback_failed", knowledge_base_id=kb_id)
        raise RuntimeError(f"创建知识库后未能读取记录: id={kb_id}")

    knowledge_base = KnowledgeBase(
        id=row["id"],
        name=row["name"],
        description=row["description"],
        created_at=row["created_at"],
    )
    logger.info("knowledge_base_created", knowledge_base_id=knowledge_base.id, name=knowledge_base.name)
    return knowledge_base
