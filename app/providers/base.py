from abc import ABC, abstractmethod
from collections.abc import Sequence
from types import TracebackType
from typing import Self


class ProviderError(RuntimeError):
    """模型服务配置或调用失败时抛出的统一异常。"""


class RerankProvider(ABC):
    """对已通过文档鉴权的候选分块进行相关性打分。"""

    @abstractmethod
    def rerank(self, query: str, documents: Sequence[str]) -> list[float]:
        """按输入顺序返回每个分块的得分，分数越大越相关。"""

    def close(self) -> None:
        """释放底层连接等资源，子类按需重写。"""


class EmbeddingProvider(ABC):
    """文本向量化（Embedding）模型的统一抽象接口。"""

    @property
    @abstractmethod
    def model_name(self) -> str:
        """当前使用的模型名称或推理接入点 ID。"""

    @property
    @abstractmethod
    def dimensions(self) -> int | None:
        """期望的向量输出维度；未显式约束时返回 None。"""

    @abstractmethod
    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """批量将文本列表转换为等长的向量列表。"""

    def embed_query(self, text: str) -> list[float]:
        """将单条查询文本转换为向量。"""
        return self.embed_texts([text])[0]

    def close(self) -> None:
        """释放底层连接等资源，子类按需重写。"""

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
