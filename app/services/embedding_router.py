"""
向量化调用路由：按模型来源把文本分给对应厂商的调用链路。

知识库（或模型中心默认）解析出的 EmbeddingConfig 里带着厂商地址，据此分流：

- 智谱（open.bigmodel.cn）：走 zhipu_embedding_client；
- 阿里云百炼（aliyuncs.com）：走 dashscope_embedding_client（DashScope SDK）；
- 火山引擎 (ark.cn-beijing.volces.com)：走 volces_embedding_client（Ark SDK，
  doubao-embedding-vision 多模态向量）；
- 百度千帆 (qianfan.baidubce.com)：走 baidu_embedding_client；
- 其余（本地部署、别家厂商）：走 embedding_client 的通用 OpenAI 兼容接口。

各家之所以要单独接，是把「模型中心的登记值」真正作用到调用上，否则会拿到
与登记维度不一致的向量：

- 智谱 embedding-3 用 dimensions 对齐 256/512/1024/2048；
- 阿里云 qwen3.7 / v4 / v3 用 dimension 对齐自定义档位；
- 火山 doubao-embedding-vision 只走 Ark 的 multimodal_embeddings，不走通用
  OpenAI /embeddings（视觉向量模型没有标准文本端点）；
- 百度千帆 v2 本身是 OpenAI 兼容端，但带「单批 16 条上限」的厂商限制，单独走。

入库（document_indexer 等各索引器）与检索（Haystack 的查询向量组件）都必须
走这同一条路由：查询向量和库里的向量必须出自同一个模型、同一个向量空间，
否则检索结果没有意义。config 必传、没有环境变量兜底 —— 拿不到配置就说明
上游没解析到模型，直接报错（见 `active_api_base`）。
"""
from typing import Optional

from app.services import (
    baidu_embedding_client,
    dashscope_embedding_client,
    embedding_client,
    volces_embedding_client,
    zhipu_embedding_client,
)
from app.services.embedding_client import EmbeddingConfig


def active_api_base(config: EmbeddingConfig) -> str:
    """实际生效的接口地址：只认调用方解析出的模型配置。"""
    return config.api_base.strip()


def embed_texts(
    texts: list[str], config: Optional[EmbeddingConfig] = None
) -> list[list[float]]:
    """把一批文本换成向量：按模型来源路由到对应厂商的调用链路，顺序与入参一致。

    config 必传。为 None 表示上游没解析到向量模型，属于配置缺失，直接报错。
    """
    if config is None:
        raise RuntimeError(
            "没有解析到向量模型，无法做向量化："
            "请到「模型中心 → 向量模型」登记一个并设为默认"
        )
    api_base = active_api_base(config)
    if zhipu_embedding_client.is_zhipu_base(api_base):
        return zhipu_embedding_client.embed_texts(texts, config)
    if dashscope_embedding_client.is_dashscope_base(api_base):
        return dashscope_embedding_client.embed_texts(texts, config)
    if volces_embedding_client.is_volces_base(api_base):
        return volces_embedding_client.embed_texts(texts, config)
    if baidu_embedding_client.is_baidu_base(api_base):
        return baidu_embedding_client.embed_texts(texts, config)
    return embedding_client.embed_texts(texts, config)