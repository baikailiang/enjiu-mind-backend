# Docling 模型部署说明

本文说明本项目的 Docling/ RapidOCR 调用链、实际需要的模型，以及将 Windows 模型缓存部署到 Linux 服务器的方法。

## 1. 项目中的调用链

入口是 `app/services/document_parser.py`：

1. worker 导入 Docling 前调用 `model_env.configure()`。
2. `DOCLING_MODEL_ROOT` 下的 `hf` 被设置为 `HF_HOME`，`docling` 被设置为 `DOCLING_CACHE_DIR`。
3. `_build_converter()` 创建 `PdfPipelineOptions`，开启 OCR、表格结构识别、公式增强、图片/表格图片生成。
4. PDF 和整个文件就是图片的输入都使用同一套 PDF/IMAGE pipeline。
5. Docling 提取普通文档中的图片后，`picture_ocr.py` 再使用 RapidOCR 对嵌入图片识别文字。
6. Docling 内部 OCR 和嵌入图片 OCR 都被强制指向 `PICTURE_OCR_MODEL_ROOT`，不会回落到 RapidOCR 包内默认目录。

音频使用 FunASR，视频使用转写/FFmpeg/在线视觉模型，向量化使用 embedding 服务；这些模型不属于本文的 Docling 模型包。

## 2. 当前 Windows 目录

当前 `.env` 的有效配置是：

```dotenv
DOCLING_MODEL_ROOT_WIN=D:/docling_models
PICTURE_OCR_MODEL_DIR_WIN=D:/docling_models/rapidocr
```

对应目录：

```text
D:/docling_models/
├── hf/       # HuggingFace 缓存：版面、表格、公式等 Docling 模型
├── docling/  # Docling 自有缓存目录；当前可为空
└── rapidocr/ # RapidOCR ONNX 模型
```

本次检查结果：

- `D:/docling_models/hf`：69 个文件，约 1.87 GB。
- `D:/docling_models/docling`：当前为空。
- `D:/docling_models/rapidocr`：3 个文件，约 31.75 MB。
- `C:/Users/w/.cache/huggingface`：仅有日志/标记文件，没有发现模型。
- `C:/Users/w/.cache/docling`：不存在。

## 3. 必须携带的模型

### 3.1 HuggingFace 缓存

必须整体复制 `D:/docling_models/hf`，不要只复制某个 snapshot 下的权重文件。必须保留每个仓库的 `refs`、`snapshots`、`blobs`（若存在）及配置文件。

当前已准备的仓库如下：

| 仓库目录 | 用途 | 是否需要 |
|---|---|---|
| `models--docling-project--docling-layout-heron` | PDF/图片版面检测 | 必需 |
| `models--docling-project--docling-models` | TableFormer 表格结构识别 | 必需；当前配置为 accurate，同时缓存中也有 fast |
| `models--docling-project--CodeFormulaV2` | 公式/代码增强 | 必需，因为项目开启 `do_formula_enrichment` |
| `models--docling-project--docling-layout-heron-101` | 兼容备用版面模型 | 当前缓存已有；通常不是本配置默认选择的模型，建议一并保留 |
| `models--docling-project--DocumentFigureClassifier-v2.5` | 图片分类 | 当前 `do_picture_classification=False`，不是当前必需；保留可避免未来启用时重新下载 |

关键权重包括：

```text
models--docling-project--docling-layout-heron/.../model.safetensors
models--docling-project--docling-models/.../model_artifacts/tableformer/accurate/tableformer_accurate.safetensors
models--docling-project--docling-models/.../model_artifacts/tableformer/fast/tableformer_fast.safetensors
models--docling-project--CodeFormulaV2/.../model.safetensors
models--docling-project--docling-layout-heron-101/.../model.safetensors
models--docling-project--DocumentFigureClassifier-v2.5/.../model.safetensors
```

`docling-models` 的 TableFormer 下载使用固定 revision `v2.3.0`；其余当前运行时模型使用对应的 `main` 引用和本地快照。生产环境建议记录快照 commit，并按版本重新构建模型包。

### 3.2 RapidOCR 模型

必须复制以下目录中的全部文件：

```text
D:/docling_models/rapidocr/
├── PP-OCRv6_det_small.onnx
├── PP-OCRv6_rec_small.onnx
└── ch_ppocr_mobile_v2.0_cls_mobile.onnx
```

这些文件分别用于文字检测、文字识别和文字方向分类，来源于 `rapidocr==3.9.2` 的 ONNXRuntime 配置。不要从其他 RapidOCR 版本复制同名或近似文件。

## 4. Linux 目录和配置

推荐 Linux 目录：

```text
/data/docling_models/
├── hf/
├── docling/
└── rapidocr/
```

将 Windows 的以下目录整体复制过去：

```text
D:/docling_models/hf       -> /data/docling_models/hf
D:/docling_models/docling  -> /data/docling_models/docling
D:/docling_models/rapidocr -> /data/docling_models/rapidocr
```

Linux `.env`：

```dotenv
DOCLING_MODEL_ROOT_LINUX=/data/docling_models
PICTURE_OCR_MODEL_DIR_LINUX=/data/docling_models/rapidocr
HF_ENDPOINT=
HF_HUB_OFFLINE=1
TRANSFORMERS_OFFLINE=1
```

生产环境不应依赖代理下载。`HTTP_PROXY`、`HTTPS_PROXY` 和 `ALL_PROXY` 只在一次性预下载时设置，验证完毕后清除。

## 5. 依赖版本

模型包应与运行 worker 的 Python 环境配套。当前验证版本：

```text
docling==2.121.0
rapidocr==3.9.2
onnxruntime==1.29.0
huggingface-hub==1.30.0
```

应使用项目实际 worker 的 Python 环境安装依赖；不要只在另一个虚拟环境下载模型。

## 6. 通过代理预下载

代理只对下载命令临时生效，例如：

```bash
export HTTP_PROXY=http://127.0.0.1:7990
export HTTPS_PROXY=http://127.0.0.1:7990
export ALL_PROXY=http://127.0.0.1:7990
export HF_HOME=/data/docling_models/hf
export HF_HUB_DISABLE_SYMLINKS=1

python -c '
from huggingface_hub import snapshot_download
snapshot_download("docling-project/docling-models", revision="v2.3.0", cache_dir="/data/docling_models/hf/hub")
snapshot_download("docling-project/CodeFormulaV2", revision="main", cache_dir="/data/docling_models/hf/hub")
snapshot_download("docling-project/docling-layout-heron", revision="main", cache_dir="/data/docling_models/hf/hub")
'
```

RapidOCR 应通过同一版本的初始化流程下载：

```bash
python -c '
from rapidocr import RapidOCR
RapidOCR(params={"Global.model_root_dir": "/data/docling_models/rapidocr"})
'
```

在 Windows 无开发者模式或无创建符号链接权限时，设置 `HF_HUB_DISABLE_SYMLINKS=1`，让 HuggingFace 使用普通文件；迁移到 Linux 后可继续使用完整缓存目录。

## 7. 离线验证

在 Linux worker 用户下执行：

```bash
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY

python scripts/check_formats.py --list
```

然后用项目真实路径构造转换器并解析一个 PDF 和一个图片：

```bash
python -c '
from pathlib import Path
from app.services.document_parser import parse_document

for source in [Path("/path/to/sample.pdf"), Path("/path/to/sample.png")]:
    out = Path("/tmp/docling-check") / source.stem
    result = parse_document(source, out, {})
    print(source, result.markdown_path, len(result.markdown), len(result.image_paths))
'
```

验证标准：

- `check_formats.py --list` 中项目声明格式全部为 `ok`。
- PDF 和图片都能生成 `content.md`。
- 扫描件/图片中的文字能够进入 Markdown。
- 含表格的 PDF 能完成表格结构识别。
- 关闭网络后不发生下载失败。
- 模型目录中的文件数量和 SHA-256 在解析前后不应变化。

## 8. 权限和常见问题

服务用户需要对 `/data/docling_models` 具有读取和目录遍历权限；模型下载完成后不需要生产 worker 写权限。不要只复制 `snapshots/<hash>` 而遗漏 HuggingFace 缓存元数据和 blob 文件。

如果出现“找不到模型”或首次运行仍下载，优先检查：

1. worker 使用的 Python 是否与预下载环境相同。
2. `DOCLING_MODEL_ROOT_LINUX` 是否实际生效。
3. `PICTURE_OCR_MODEL_DIR_LINUX` 是否指向含 3 个 ONNX 文件的目录。
4. HuggingFace 仓库目录是否整体复制。
5. 是否在导入 Docling 前调用了 `model_env.configure()`。
6. 是否误设置了 `HF_ENDPOINT` 或残留了代理环境变量。

回滚时保留旧模型目录，切换 `/data/docling_models` 的版本化软链接即可，不要直接删除现有缓存。
