"""
向量化调用路由：按模型来源把文本分给对应厂商的调用链路。

知识库（或模型中心默认）解析出的 EmbeddingConfig 里带着厂商地址，据此分流：

- 智谱（open.bigmodel.cn）：走 zhipu_embedding_client，调用时把登记维度通过
  dimensions 传给服务端（embedding-3 支持自定义档位），返回向量与登记值一致；
- 阿里云百炼（aliyuncs.com）：走 dashscope_embedding_client（DashScope SDK），
  同理对支持自定义维度的模型传 dimension；
- 其余（本地部署、别家厂商）：走 embedding_client 的通用 OpenAI 兼容接口。

不路由的话智谱 / 阿里云也都能调通（它们的接口兼容 OpenAI 协议），但通用链路
不带维度参数：手填的非默认档会拿到默认档的向量，与登记维度对不上，在维度
校验那一步报错——知识库选了模型却导不进去。

入库（document_indexer 等各索引器）与检索（Haystack 的查询向量组件）都必须
走这同一条路由：查询向量和库里的向量必须出自同一个模型、同一个向量空间，
否则检索结果没有意义。config 为 None 时（settings 环境兜底）按 settings 里的
地址走同一套路由。
"""
from typing import Optional

from app.core.config import settings
from app.services import (
    dashscope_embedding_client,
    embedding_client,
    zhipu_embedding_client,
)
from app.services.embedding_client import EmbeddingConfig


def active_api_base(config: Optional[EmbeddingConfig]) -> str:
    """实际生效的接口地址：知识库（或模型中心）解析出的优先，没有则 settings 兜底。"""
    return (
        config.api_base if config is not None else settings.EMBEDDING_API_BASE
    ).strip()


def embed_texts(
    texts: list[str], config: Optional[EmbeddingConfig] = None
) -> list[list[float]]:
    """把一批文本换成向量：按模型来源路由到对应厂商的调用链路，顺序与入参一致。"""
    api_base = active_api_base(config)
    if zhipu_embedding_client.is_zhipu_base(api_base):
        return zhipu_embedding_client.embed_texts(texts, config)
    if dashscope_embedding_client.is_dashscope_base(api_base):
        return dashscope_embedding_client.embed_texts(texts, config)
    return embedding_client.embed_texts(texts, config)
