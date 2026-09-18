"""分块策略的离线评测：把「结构切分」和「语义切分」放在同一套语料上对拍。

为什么要有这个脚本：单元测试只能保证「边界算法按设计走」，证明不了切得**更好**。
这里回答的是效果问题——同样的检索、同样的向量，只换切法，命中质量有没有变好。

测两组指标
----------
1. 切分质量（不需要检索）
   - 边界召回：真实话题切换处，有多少真的成了块的起点
   - 主题纯度：每块里占比最大的那个话题的字数占比，平均后越接近 1 越好
     （一块讲一件事，检索命中的才是完整的一件事）
2. 检索质量
   - Recall@5：每个话题一个问题，前 5 条里有没有该话题的块
   - MRR：第一条命中的排名的倒数平均

向量来源
--------
`--embedder fake`（默认）用确定性的离线假向量（相邻二元字组哈希），随时可跑、
零成本，用来做**相对比较**是成立的；但它不是真模型，绝对数字不能当线上预期。
`--embedder http` 走 `embedding_client`（需要配 EMBEDDING_API_BASE），那才是线上口径。

用法
----
    python scripts/eval_chunking.py                    # 内置合成语料 + 假向量
    python scripts/eval_chunking.py --embedder http    # 打真实向量服务
    python scripts/eval_chunking.py --corpus my.json   # 用真实语料（含人工标注）
    python scripts/eval_chunking.py --json out.json    # 落原始指标

语料格式（--corpus）
--------------------
    [{"id": "手册A",
      "text": "把正文按段落用空行拼起来",
      "topics": ["话题名", ...],          # 与段落一一对应，按出现顺序
      "queries": [{"topic": "话题名", "q": "用户会问的那句话"}, ...]}]
退出码 1 表示「语义切分没有比结构切分更好」，可以直接拿来当上线闸门。
"""
import argparse
import json
import re
import statistics
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.services import text_chunker  # noqa: E402

# ── 语料：按话题合成的文档，话题边界因此有精确的 ground truth ──────────────
#
# 两条约束是踩出来的，改语料时必须一起满足：
# 1. 每个话题用**自己的措辞和自己的词库**。一开始图省事让所有话题共用一套句式、
#    只换名词，结果同一位置的段落句式相同，边界处的相似度反而是全篇最高的
#    （0.51 对 0.19），断点全被带偏——测的是「句式重合」不是「话题重合」。
# 2. 段落的**尺度要和生产阈值匹配**。语料每段只有 30 字时，一个话题才 120 字，
#    正好等于「最小块长」，算法会（正确地）拒绝切分，评测就没有区分度了。
#    这里每段 50~60 字、每话题 5 段，一个话题约 280 字，与 max_chars=512 /
#    min_chunk=120 的生产默认值相称。
TOPIC_DOCS: dict[str, list[str]] = {
    "减速器选型": [
        "减速器的额定扭矩必须和齿轮传动比一起核算，轴承选型与机壳散热只要有一项不匹配，就要回到负载谱重新算一遍。",
        "现场核对电机转速与机壳温升，再用润滑油牌号去复核负载的历史数据，超出样本范围的工况要单独标注原因和负责人。",
        "传动比偏高的时候先查轴承间隙，机壳温升和润滑油压力要同步记录在巡检表上，异常波动必须在当班之内上报处理。",
        "齿轮的额定扭矩按传动比分级，润滑油每班巡检并登记一次，连续三个班次的样本都正常才允许放宽巡检频次。",
        "选型报告要写清减速器的额定扭矩、齿轮传动比、轴承寿命和机壳散热这四项，缺任何一项都不能提交评审。",
    ],
    "凭证装订": [
        "凭证的装订顺序必须和记账凭证的编号完全一致，附件张数与金额只要对不上，就要退回原岗位重新整理。",
        "月末结账之后把原始凭证按月份归集，再用骑缝章复核档案柜的存放位置，跨月借阅要单独登记归还日期。",
        "编号跳号的时候先查附件清单，结账日期和档案柜编号要同步登记在册，连续两次跳号必须书面说明原因。",
        "原始凭证按月份装订成册，骑缝章每册加盖并在档案柜登记一次，保管期满的册子要走销毁审批流程。",
        "归档说明要写清凭证册的起止编号、附件张数、装订人和复核人这四项，缺任何一项都不能入柜归档。",
    ],
    "咖啡烘焙": [
        "咖啡生豆的含水率必须和脱水时长一起算，一爆时间与火力设定只要有一项偏离，就要重做当锅的烘焙曲线。",
        "上机之前核对生豆含水率与滚筒火力，再用发展期时长复核风味记录，偏离基准的批次要单独烘焙留样。",
        "含水率偏高的时候先拉长脱水阶段，一爆温度和发展期火力要同步记录在烘焙日志上，苦味明显要缩短发展期。",
        "生豆的含水率按批次分级存放，发展期每锅记录风味并留样一次，连续三锅风味稳定才允许合并入库。",
        "烘焙记录要写清含水率分级、脱水时长、一爆温度和发展期时长这四项，缺任何一项都不能贴上出品标签。",
    ],
    "药品冷链": [
        "冷链的温控区间必须和药品效期一起核对，冷藏车验证与温度记录仪只要有一项不合格，就不能安排发运。",
        "装车之前核对温度记录仪与冷藏车制冷机组，再用偏差报告复核报警阈值，超出区间的批次要单独隔离。",
        "温控越界的时候先查封车记录，温度记录仪和报警日志要同步上报质量部门，偏差必须在当天完成评估。",
        "冷链药品按温区分级存放，冷藏车每趟校准温度记录仪并留档一次，连续十趟无偏差才允许延长校准周期。",
        "发运记录要写清温控区间、记录仪编号、偏差处理和质量放行这四项，缺任何一项都不能出库发运。",
    ],
    "隧道支护": [
        "隧道的围岩级别必须和锚杆长度一起判定，喷射混凝土强度与初支厚度只要有一项不足，就不能继续进尺。",
        "开挖之前核对超前预报与围岩收敛数据，再用初支厚度复核锚杆间距，变形超限的段落要立刻加密支护。",
        "围岩破碎的时候先加密锚杆，喷射混凝土回弹量和收敛量测要同步记录在班报上，异常收敛必须停止掘进。",
        "超前预报按围岩分级实施，初支每循环量测收敛并登记一次，连续五个循环稳定才允许放缓量测频次。",
        "支护记录要写清围岩级别、锚杆间距、喷射混凝土强度和收敛量测这四项，缺任何一项都不能验收初支。",
    ],
}

QUERIES: dict[str, str] = {
    "减速器选型": "减速器的额定扭矩和齿轮传动比怎么确定",
    "凭证装订": "凭证装订顺序和编号对不上怎么处理",
    "咖啡烘焙": "咖啡生豆含水率偏高时烘焙曲线怎么改",
    "药品冷链": "冷链温控越界之后偏差怎么上报处理",
    "隧道支护": "隧道围岩破碎时锚杆和初支怎么加密",
}


def build_synthetic_corpus(topic_names: list[str] | None = None) -> list[dict]:
    """合成一篇文档：若干话题依次排开，段落与话题的对应关系就是 ground truth。"""
    names = topic_names or list(TOPIC_DOCS)
    paragraphs: list[str] = []
    topics: list[str] = []
    for name in names:
        for paragraph in TOPIC_DOCS[name]:
            paragraphs.append(paragraph)
            topics.append(name)
    queries = [{"topic": name, "q": QUERIES[name]} for name in names]
    return [{
        "id": "合成语料",
        "text": "\n\n".join(paragraphs),
        "paragraphs": paragraphs,
        "topics": topics,
        "queries": queries,
    }]


def build_corpus() -> list[dict]:
    """四篇文档：话题顺序 / 组合各不相同，避免结论只来自一篇的巧合。

    最后一篇是「单一话题的长文」——它没有真实边界，用来盯「不要为了切而切」。
    """
    names = list(TOPIC_DOCS)
    docs = [
        build_synthetic_corpus(names)[0],
        build_synthetic_corpus([names[2], names[0], names[3], names[4]])[0],
        build_synthetic_corpus([names[4], names[1], names[2]])[0],
    ]
    docs[1]["id"] = "合成语料·乱序"
    docs[2]["id"] = "合成语料·三话题"

    single = build_synthetic_corpus([names[1]])[0]
    single["id"] = "合成语料·单话题长文"
    single["topics"] = [names[1]] * len(single["paragraphs"])
    single["queries"] = []
    # 单话题长文：重复排到够长，看看会不会被切碎
    single["paragraphs"] = single["paragraphs"] * 4
    single["topics"] = [names[1]] * len(single["paragraphs"])
    single["text"] = "\n\n".join(single["paragraphs"])
    docs.append(single)
    return docs


# ── 向量 ────────────────────────────────────────────────────────────


def fake_embedder(dim: int = 1024):
    """确定性离线假向量：相邻二元字组哈希。用 crc32，不用每个进程都会变的内置 hash。"""

    def embed(texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            vector = [0.0] * dim
            chars = re.sub(r"\s+", "", text)
            for index in range(len(chars) - 1):
                vector[zlib.crc32(chars[index : index + 2].encode("utf-8")) % dim] += 1.0
            vectors.append(vector)
        return vectors

    return embed


def http_embedder():
    from app.services import embedding_client

    if not embedding_client.is_configured():
        raise SystemExit(
            "没有配置向量服务：请设置 EMBEDDING_API_BASE（以及 KEY / MODEL / DIM）后再用 "
            "--embedder http；离线自测请用默认的 --embedder fake"
        )
    return lambda texts: embedding_client.embed_texts(texts)


def cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    na = sum(a * a for a in left) ** 0.5
    nb = sum(b * b for b in right) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


# ── 指标 ────────────────────────────────────────────────────────────


def chunk_members(chunk_text: str, paragraphs: list[str], cursor: int) -> tuple[list[int], int]:
    """块是连续段落拼起来的：从 cursor 往下逐个吃掉，返回成员下标与新的 cursor。"""
    members: list[int] = []
    remaining = chunk_text
    while cursor < len(paragraphs):
        paragraph = paragraphs[cursor]
        position = remaining.find(paragraph)
        if position == -1:
            break
        members.append(cursor)
        remaining = remaining[position + len(paragraph) :]
        cursor += 1
        if not remaining.strip():
            break
    return members, cursor


def evaluate_document(doc: dict, chunks: list[text_chunker.TextChunk]) -> dict:
    paragraphs = doc["paragraphs"]
    topics = doc["topics"]
    cursor = 0
    purity: list[float] = []
    starts: list[int] = []
    for chunk in chunks:
        members, cursor = chunk_members(chunk.text, paragraphs, cursor)
        if not members:
            continue
        starts.append(members[0])
        counted: dict[str, int] = {}
        for member in members:
            counted[topics[member]] = counted.get(topics[member], 0) + len(paragraphs[member])
        total = sum(counted.values()) or 1
        purity.append(max(counted.values()) / total)
    # 真实话题切换处 = 话题名变化的段落下标
    truth = {index for index in range(1, len(topics)) if topics[index] != topics[index - 1]}
    # 被切开的真实边界 = 成了某块起点的那些（下标 0 不算「切开」）
    started = set(starts) - {0}
    return {
        "boundary_recall": len(truth & started) / len(truth) if truth else 1.0,
        "purity": statistics.mean(purity) if purity else 0.0,
        "chunks": len(chunks),
        "avg_chars": statistics.mean([len(c.text) for c in chunks]) if chunks else 0.0,
        "starts": starts,
        "truth": sorted(truth),
    }


def evaluate_retrieval(doc: dict, chunks: list[text_chunker.TextChunk], embedder, top_k: int = 5) -> dict:
    """每个话题问一句，看前 top_k 条里有没有该话题的块。

    没有查询的文档（比如单一话题的长文）返回 None——它不该被算进检索均值，
    否则会以 0 分混进来把均值拉低。
    """
    if not doc["queries"]:
        return {"recall": None, "mrr": None, "hits": 0, "total": 0}
    if not chunks:
        return {"recall": 0.0, "mrr": 0.0, "hits": 0, "total": len(doc["queries"])}
    paragraphs = doc["paragraphs"]
    topics = doc["topics"]

    # 每块的主话题（占字符最多的那个）
    cursor = 0
    dominant: list[str | None] = []
    for chunk in chunks:
        members, cursor = chunk_members(chunk.text, paragraphs, cursor)
        if not members:
            dominant.append(None)
            continue
        counted: dict[str, int] = {}
        for member in members:
            counted[topics[member]] = counted.get(topics[member], 0) + len(paragraphs[member])
        dominant.append(max(counted, key=counted.get))

    chunk_vectors = embedder([c.text for c in chunks])
    hits = 0
    reciprocal: list[float] = []
    for item in doc["queries"]:
        query_vector = embedder([item["q"]])[0]
        ranked = sorted(
            range(len(chunks)),
            key=lambda i: cosine(query_vector, chunk_vectors[i]),
            reverse=True,
        )[:top_k]
        rank = next((i for i, index in enumerate(ranked) if dominant[index] == item["topic"]), None)
        if rank is not None:
            hits += 1
            reciprocal.append(1.0 / (rank + 1))
        else:
            reciprocal.append(0.0)
    return {
        "recall": hits / len(doc["queries"]) if doc["queries"] else 0.0,
        "mrr": statistics.mean(reciprocal) if reciprocal else 0.0,
        "hits": hits,
        "total": len(doc["queries"]),
    }


# ── 主流程 ──────────────────────────────────────────────────────────


def run(corpus: list[dict], embedder, label: str) -> dict:
    rows = []
    for doc in corpus:
        options = text_chunker.options_from_config({"chunkStrategy": "semantic"})
        structural = text_chunker.chunk_markdown(doc["text"], options)
        semantic = text_chunker.chunk_markdown(doc["text"], options, embedder=embedder)
        rows.append({
            "id": doc["id"],
            "structural": {**evaluate_document(doc, structural), **evaluate_retrieval(doc, structural, embedder)},
            "semantic": {**evaluate_document(doc, semantic), **evaluate_retrieval(doc, semantic, embedder)},
        })

    def mean(arm: str, key: str) -> float:
        values = [row[arm][key] for row in rows if row[arm].get(key) is not None]
        return statistics.mean(values) if values else 0.0

    summary = {
        "label": label,
        "docs": len(rows),
        "structural": {key: mean("structural", key) for key in
                       ("boundary_recall", "purity", "recall", "mrr", "chunks", "avg_chars")},
        "semantic": {key: mean("semantic", key) for key in
                     ("boundary_recall", "purity", "recall", "mrr", "chunks", "avg_chars")},
        "rows": rows,
    }
    return summary


def render(summary: dict) -> str:
    lines = []
    lines.append(f"语料：{summary['docs']} 篇｜向量：{summary['label']}")
    lines.append("")
    lines.append("| 指标 | 结构切分 | 语义切分 | 变化 |")
    lines.append("| --- | --- | --- | --- |")
    labels = [
        ("boundary_recall", "边界召回（真实切换处被切开）"),
        ("purity", "主题纯度（一块讲一件事）"),
        ("recall", "Recall@5"),
        ("mrr", "MRR"),
        ("chunks", "平均块数"),
        ("avg_chars", "平均块长（字）"),
    ]
    for key, name in labels:
        before = summary["structural"][key]
        after = summary["semantic"][key]
        if key in ("chunks", "avg_chars"):
            delta = f"{after - before:+.2f}"
        else:
            delta = f"{after - before:+.3f}"
        lines.append(f"| {name} | {before:.3f} | {after:.3f} | {delta} |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="分块策略离线评测")
    parser.add_argument("--embedder", choices=["fake", "http"], default="fake")
    parser.add_argument("--corpus", help="真实语料 JSON（含人工标注的 topics / queries）")
    parser.add_argument("--json", dest="json_out", help="把原始指标写到这个文件")
    parser.add_argument("--quiet", action="store_true", help="只输出结论")
    parser.add_argument("--verbose", action="store_true", help="逐篇打印块起点与真实边界")
    args = parser.parse_args()

    if args.corpus:
        corpus = json.loads(Path(args.corpus).read_text(encoding="utf-8"))
        for doc in corpus:
            doc.setdefault("paragraphs", [p for p in doc["text"].split("\n\n") if p.strip()])
        label = args.embedder
    else:
        corpus = build_corpus()
        label = f"{args.embedder}（合成语料）"

    embedder = fake_embedder() if args.embedder == "fake" else http_embedder()
    summary = run(corpus, embedder, label)

    print(render(summary))
    if args.verbose:
        print("\n逐篇：块起点 / 真实边界")
        for row in summary["rows"]:
            print(f"  {row['id']}")
            for arm, name in (("structural", "结构"), ("semantic", "语义")):
                print(f"    {name}: 起点 {row[arm]['starts']}  真实 {row[arm]['truth']}"
                      f"  召回 {row[arm]['boundary_recall']:.2f}  纯度 {row[arm]['purity']:.2f}")
    if args.embedder == "fake" and not args.quiet:
        print("\n注意：上面用的是离线假向量，只能看**相对变化**，不代表线上绝对效果。"
              "\n      真实口径请加 --embedder http（需要先配好 EMBEDDING_API_BASE）。")

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # 上线闸门：真实边界要抓得住，且不能把切分质量或检索搞差
    structural, semantic = summary["structural"], summary["semantic"]
    problems = []
    if semantic["boundary_recall"] < 0.8:
        problems.append(f"边界召回 {semantic['boundary_recall']:.2f} < 0.8")
    if semantic["boundary_recall"] < structural["boundary_recall"]:
        problems.append("边界召回不如结构切分")
    if semantic["purity"] < structural["purity"] - 0.05:
        problems.append(f"主题纯度回退超过 0.05（{semantic['purity']:.3f} 对 {structural['purity']:.3f}）")
    if semantic["recall"] < structural["recall"]:
        problems.append(f"Recall@5 变差（{semantic['recall']:.3f} 对 {structural['recall']:.3f}）")
    if problems:
        print("\n未通过：" + "；".join(problems))
        return 1
    print("\n通过：语义切分在切分质量与检索指标上都不劣于结构切分。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
