"""给测试环境灌入专家市场数据（26 条，可翻页 / 可搜索 / 可安装）。

用法：
    PYTHONPATH=. python scripts/seed_expert_market.py
"""
import io
import json
import tarfile
import time
from typing import Iterable

import httpx
from sqlalchemy import text

from app.db.session import engine

API = "http://127.0.0.1:8000/api/v1"
USERNAME = "enjiu-admin"
PASSWORD = "Enjiu@2026"

CATEGORIES = ["教研", "教学", "采购", "行政"]
NAMES = [
    ("校本教研专家", "教研", "整理校本教研记录、输出教研纪要"),
    ("作业设计专家", "教学", "按课标与学情设计分层作业"),
    ("课堂观察专家", "教学", "生成观察量表并汇总课堂记录"),
    ("命题审核专家", "教学", "审核测评卷的难度与覆盖面"),
    ("成绩分析专家", "教学", "汇总班级成绩并给出分层建议"),
    ("教案评审专家", "教学", "按模板评审教案完整性"),
    ("说课稿专家", "教学", "把教学设计改写成说课稿"),
    ("阅读计划专家", "教学", "按年级制定整本书阅读计划"),
    ("实验课安全专家", "教学", "生成实验课安全清单"),
    ("家校沟通专家", "行政", "起草家长会与家访沟通稿"),
    ("排课协调专家", "行政", "按师资与场地协调排课"),
    ("档案归档专家", "行政", "按规范整理教学档案"),
    ("会议纪要专家", "行政", "把会议录音整理成纪要"),
    ("招标文件专家", "采购", "拆解招标技术参数并逐项对照"),
    ("报价审核专家", "采购", "核对报价金额、交期与币种"),
    ("供应商评估专家", "采购", "按交付与质量给供应商打分"),
    ("合同风险专家", "采购", "标注合同中的付款与违约条款"),
    ("资产盘点专家", "行政", "生成盘点表与差异说明"),
    ("安全巡检专家", "行政", "输出巡检路线与问题清单"),
    ("社团活动专家", "教学", "设计社团活动方案与排期"),
    ("心理辅导专家", "教学", "整理个别辅导记录与跟进建议"),
    ("课题申报专家", "教研", "按申报书结构组织论证材料"),
    ("论文润色专家", "教研", "润色教研论文的中英文表达"),
    ("课程纲要专家", "教研", "编写学期课程纲要"),
    ("质量监测专家", "教研", "设计质量监测指标与抽样方案"),
    ("教师培训专家", "教研", "排布校本培训课程"),
]


def expert_bundle(bundle: str, name: str, category: str, description: str) -> bytes:
    plugin = {
        "format": "enjiu-expert-1",
        "bundle": bundle,
        "version": "1.0.0",
        "displayName": name,
        "profession": category,
        "displayDescription": description,
        "category": category,
        "tags": [category],
        "quickPrompts": [f"帮我{name[:2]}一次"],
        "agentName": "main",
        "agents": ["main"],
        "skills": [{"id": "guide", "name": name + "流程", "version": "1", "tools": ["read_text"]}],
        "permissions": {
            "tools": ["read_text"],
            "connectors": [],
            "limits": {"timeoutSeconds": 900, "maxToolCalls": 24},
        },
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        def add(path: str, content: bytes) -> None:
            info = tarfile.TarInfo(path)
            info.size = len(content)
            info.mtime = int(time.time())
            archive.addfile(info, io.BytesIO(content))

        add("plugin.json", json.dumps(plugin, ensure_ascii=False).encode())
        add("agents/main.md", f"你是{name}，负责{description}。".encode())
        add("skills/guide/SKILL.md", f"# {name}\n\n1. 收集材料\n2. 输出结果\n".encode())
    return buffer.getvalue()


def login(client: httpx.Client) -> str:
    response = client.post(API + "/auth/login", data={"username": USERNAME, "password": PASSWORD})
    response.raise_for_status()
    return response.json()["access_token"]


def main() -> None:
    with httpx.Client(timeout=60) as client:
        token = login(client)
        headers = {"Authorization": "Bearer " + token}
        created = 0
        for index, (name, category, description) in enumerate(NAMES, start=1):
            bundle = f"seed-expert-{index:02d}"
            payload = expert_bundle(bundle, name, category, description)
            access_kind = "free"
            if index in (7, 13):
                access_kind = "paid"
            elif index == 19:
                access_kind = "subscription"
            response = client.post(
                API + "/expert-market/publish",
                headers=headers,
                files={"package": (bundle + ".tar.gz", payload, "application/gzip")},
                data={
                    "changelog": "测试环境种子数据",
                    "visibility": "public",
                    "access_kind": access_kind,
                    "publisher_name": "测试管理员",
                },
            )
            if response.status_code >= 400:
                print("失败", bundle, response.status_code, response.text[:160])
                continue
            created += 1
        print("发布成功条数:", created)

    # 安装量分散开，便于验证「最热」排序
    with engine.begin() as conn:
        rows = conn.execute(text("select id from expert_market_items order by id")).fetchall()
        for offset, (item_id,) in enumerate(rows):
            conn.execute(
                text("update expert_market_items set install_count = :c where id = :id"),
                {"c": (offset * 7) % 40, "id": item_id},
            )
        total = conn.execute(text("select count(*) from expert_market_items")).scalar()
        print("市场条目总数:", total)


if __name__ == "__main__":
    main()
