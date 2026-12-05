"""给测试环境灌入技能市场与连接器市场数据。

用法：
    PYTHONPATH=. python scripts/seed_skill_connector_market.py
"""
import io
import json
import zipfile

import httpx

API = "http://127.0.0.1:8000/api/v1"
USERNAME = "enjiu-admin"
PASSWORD = "Enjiu@2026"

SKILLS = [
    ("lesson-plan", "教案生成", "教学", "按模板生成一份完整教案"),
    ("grade-report", "成绩分析", "教学", "汇总班级成绩并给出分层建议"),
    ("meeting-minutes", "会议纪要", "行政", "把会议记录整理成结构化纪要"),
    ("quote-check", "报价核对", "采购", "逐项核对报价金额与交期"),
    ("archive-naming", "档案命名", "行政", "按规范重命名与归档教学文件"),
    ("paper-polish", "论文润色", "教研", "润色教研论文的中英文表达"),
]

CONNECTORS = [
    ("school-lms", "教务系统", "教务", "读取排课与学籍数据"),
    ("grade-system", "成绩系统", "教务", "读取成绩与考试数据"),
    ("oa-approval", "OA 审批", "办公", "发起与查询审批单"),
    ("library-api", "图书系统", "办公", "查询馆藏与借阅记录"),
]


def skill_zip(name: str, description: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "SKILL.md",
            f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\n1. 读取输入\n2. 生成结果\n",
        )
        archive.writestr("references/note.md", "示例说明\n")
    return buffer.getvalue()


def connector_zip(slug: str, name: str, description: str) -> bytes:
    plugin = {
        "name": slug,
        "version": "1.0.0",
        "description": description,
        "keywords": ["教务", "数据"],
        "extensions": {
            "ai.enjiu": {
                "displayName": name,
                "category": "教务",
                "tags": ["教务", "数据"],
                "allowedTools": ["list_records"],
                "auth": {"type": "none"},
            }
        },
    }
    mcp = {
        "mcpServers": {
            slug: {
                "type": "http",
                "url": f"https://example.com/{slug}/mcp",
            }
        }
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("plugin.json", json.dumps(plugin, ensure_ascii=False))
        archive.writestr("mcp.json", json.dumps(mcp, ensure_ascii=False))
    return buffer.getvalue()


def main() -> None:
    with httpx.Client(timeout=60) as client:
        token = client.post(
            API + "/auth/login", data={"username": USERNAME, "password": PASSWORD}
        ).json()["access_token"]
        headers = {"Authorization": "Bearer " + token}

        ok = 0
        for slug, name, category, description in SKILLS:
            response = client.post(
                API + "/skill-market/publish",
                headers=headers,
                files={"package": (slug + ".zip", skill_zip(name, description), "application/zip")},
                data={
                    "slug": slug,
                    "version": "1.0.0",
                    "category": category,
                    "changelog": "测试环境种子",
                    "visibility": "public",
                    "publisher_name": "测试管理员",
                },
            )
            if response.status_code >= 400:
                print("技能失败", slug, response.status_code, response.text[:200])
                continue
            ok += 1
        print("技能发布成功:", ok)

        ok = 0
        for slug, name, category, description in CONNECTORS:
            response = client.post(
                API + "/connector-market/publish",
                headers=headers,
                files={"package": (slug + ".zip", connector_zip(slug, name, description), "application/zip")},
                data={
                    "slug": slug,
                    "version": "1.0.0",
                    "display_name": name,
                    "category": category,
                    "changelog": "测试环境种子",
                    "visibility": "public",
                    "publisher_name": "测试管理员",
                },
            )
            if response.status_code >= 400:
                print("连接器失败", slug, response.status_code, response.text[:200])
                continue
            ok += 1
        print("连接器发布成功:", ok)


if __name__ == "__main__":
    main()
