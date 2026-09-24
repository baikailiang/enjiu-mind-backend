# 原文档存储适配器（Storage Adapter）

知识库上传的**原文档**（课件 / PDF / Office / 教学音视频源文件）与底层介质解耦：
本地磁盘与自建 MinIO / S3 一键切换，满足「数据不出校」的私有化交付。

## 架构

```
上传端点 ──┐                              ┌─ LocalStorage   （STORAGE_LOCAL_ROOT，默认 UPLOAD_DIR）
           ├─ BaseStorage（统一接口）──────┤
解析/下载/ ─┘                              └─ MinioStorage   （MinIO/S3，惰性 SDK）
媒体播放                                        │
                                               └─ 本地缓存（STORAGE_CACHE_DIR）：解析器
                                                  （docling/FunASR/FFmpeg）与播放器照常
                                                  拿本地文件/流，对存储介质无感知
```

- 工厂 `get_storage()`（`app/services/storage/__init__.py`）：`STORAGE_TYPE=local|minio`
  单开关切换，业务层零感知；默认 local 零外部依赖。
- 对象 key 规范（多租户隔离路径）：
  `tenants/{tenant_id}/knowledge_bases/{kb_id}/documents/{task_id}_{safe_name}`
- `build_object_key` 统一生成；local 驱动 key 即相对路径，minio 即对象名。

## 兼容设计（零破坏）

1. **解析管线不动一行**：docling / FunASR / FFmpeg 都是本地文件消费者，
   `import_task_service.resolve_source_path(task)` 把对象统一解析成本地路径
   （minio → 下载到缓存目录，存在即复用；local → 直取），`_parse_document`
   只是把 `Path(task.source_path)` 换成了这个等价路径。
2. **存量数据三态兼容**：任务行新增 `storage_key / storage_driver`（迁移
   `0023`，均可空）。读取顺序：minio 标签 → 缓存下载；local 标签 → 根目录取；
   无标签（存量）→ 旧的 `source_path` 绝对路径（受控目录校验照旧）。
3. **local 模式下 source_path 仍是绝对路径**，一切旧读取方（快照、下载、
   媒体、删除）行为不变；`uploads/kb_*` 存量布局不动，新文件按租户规范路径存放。
4. **MinIO 不可用不炸服务**：工厂抛 `StorageUnavailable`，上传端点转 503 人话
   提示（不静默降级，避免数据落错位置）；默认 local 完全不依赖 minio SDK。

## 音视频 Range 206（硬指标）

- **local**：媒体端点（`/chat/media/{task_id}`）沿用既有自实现 Range（Starlette
  0.37 的 FileResponse 不支持 206，此前已自研，1MB 分块回读）。
- **minio**：`_proxy_object_storage` 把 Range 头转发给 MinIO（服务端切片），
  响应按块流式转发（`iterate_range`，8MB 分段），**大视频绝不整体进内存**。
- 两种模式响应头一致：`Accept-Ranges: bytes` + 206 + `Content-Range`。

## 配置（.env）

见 `.env.example` 的「原文档存储适配器」段。要点：
- `STORAGE_TYPE=local|minio`；`STORAGE_LOCAL_ROOT` 留空沿用 `UPLOAD_DIR`；
- MinIO 端点不带 scheme；桶不存在时自动创建；
- 回滚：`.env` 切回 `local` 即可（minio 时期的任务需把对象导回本地对应 key 路径，
  或保留 minio 配置只读访问——读取按任务行的 driver 标签路由，混跑兼容）。

## 测试（tests/test_storage_adapter.py，20 个）

- Local 驱动：读写回环 / 零拷贝 download_to / delete-exists-stat / iterate_range
  / key 租户隔离布局 / 越界 key（含 Windows pathlib 的 `/x` 语义陷阱）拒绝。
- MinIO 驱动（假客户端打桩）：save/open / 缓存复用（不重复请求）/ 删除清缓存 /
  区间转发。
- 工厂：默认 local；未知类型回落；minio 未配置 → 人话 StorageUnavailable。
- API 集成：上传 → storage_key 打标 + 文件落 `tenants/3/knowledge_bases/7/...`
  + source_path 仍绝对路径；resolve 三态（新 local / 存量绝对路径）；删除任务
  清存储对象；minio 不可用上传 503；上传后媒体 Range 切片数据正确。
