"""
Haystack 2.x 封装层。

这个包**不含任何业务逻辑**：解析、分块、向量化、入库的实现全都在
`app/services` 下，本包只是把它们包成 Haystack 的自定义组件（`@component`），
再用 `Pipeline` 把组件连成两条流水线：

- 入库流水线（`build_indexing_pipeline`）：解析 -> 分块 -> bge-m3 -> Milvus。
  与 worker 现有的入库路径（`import_task_service` -> `*_indexer`）产出完全一致的
  记录，两条路可以并存；Haystack 这条的价值是把每一步显式拆开，方便替换、观测、
  以及接下来往上叠 reranker 之类的环节。
- 查询流水线（`build_query_pipeline` / `build_rag_pipeline`）：
  问题 -> bge-m3 -> Milvus 检索（-> 提示词 -> 大模型作答）。

音视频命中的结果里带 `start_time`（秒），前端拿它直接把播放器 seek 到对应位置，
见 `documents.to_document`。

两点使用提示：

1. `import haystack` 自己会拉起 torch（`haystack/utils/device.py` 要探测设备），
   所以接检索接口时**在处理函数里再 import 本包**，别放在模块顶层——API 进程的
   启动时间不该为此多花一两秒。worker 里 import docling 也是同样的处理。
2. 本包内的 `import haystack` 走的是绝对导入，拿到的是外部的 haystack-ai，
   不会被这个同名子包遮住（Python 3 默认绝对导入）。
"""
from app.haystack.pipelines import (
    build_indexing_pipeline,
    build_query_pipeline,
    build_rag_pipeline,
    index_media,
    search,
)

__all__ = [
    "build_indexing_pipeline",
    "build_query_pipeline",
    "build_rag_pipeline",
    "index_media",
    "search",
]
