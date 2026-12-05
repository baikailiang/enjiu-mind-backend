"""创建/重置测试账号（幂等）。

用法：
    PYTHONPATH=. python scripts/create_test_accounts.py
"""
from sqlalchemy import text

from app.core.security import get_password_hash
from app.db.session import engine

PASSWORD = "Enjiu@2026"
ACCOUNTS = [
    ("enjiu-admin", True),   # 管理端账号：可发布/下架市场条目
    ("enjiu-tester", False),  # 普通账号：只浏览与安装
]


def main() -> None:
    with engine.begin() as conn:
        tenant_id = conn.execute(text("select id from tenants order by id limit 1")).scalar()
        if not tenant_id:
            raise SystemExit("没有可用租户，请先初始化数据库")
        for username, superuser in ACCOUNTS:
            hashed = get_password_hash(PASSWORD)
            exists = conn.execute(
                text("select id from users where username = :u"), {"u": username}
            ).scalar()
            if exists:
                conn.execute(
                    text(
                        "update users set hashed_password = :p, is_active = 1, "
                        "is_superuser = :s, tenant_id = :t where id = :id"
                    ),
                    {"p": hashed, "s": int(superuser), "t": tenant_id, "id": exists},
                )
                print(f"已重置 {username}（id={exists}, superuser={superuser}）")
            else:
                conn.execute(
                    text(
                        "insert into users (username, hashed_password, is_active, is_superuser, tenant_id) "
                        "values (:u, :p, 1, :s, :t)"
                    ),
                    {"u": username, "p": hashed, "s": int(superuser), "t": tenant_id},
                )
                print(f"已创建 {username}（superuser={superuser}）")
        rows = conn.execute(
            text("select id, username, is_superuser, tenant_id from users order by id")
        ).fetchall()
        print("当前账号：", rows)
    print(f"统一密码：{PASSWORD}")


if __name__ == "__main__":
    main()
