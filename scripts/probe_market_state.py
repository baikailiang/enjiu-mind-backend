"""一次性探查脚本：看库里现有哪些账号 / 租户 / 市场数据。"""
from sqlalchemy import text

from app.db.session import engine


def main() -> None:
    with engine.connect() as conn:
        for sql, label in [
            ("select count(*) from users", "users 总数"),
            ("select id, username, is_active, is_superuser, tenant_id from users order by id limit 20", "users 明细"),
            ("select id, name from tenants order by id limit 10", "tenants"),
            ("select count(*) from expert_market_items", "专家市场条目"),
            ("select count(*) from skill_market_items", "技能市场条目"),
            ("select count(*) from connector_market_items", "连接器市场条目"),
        ]:
            try:
                rows = conn.execute(text(sql)).fetchall()
                print(label, "->", rows)
            except Exception as error:  # noqa: BLE001
                print(label, "ERROR:", str(error).splitlines()[0][:160])


if __name__ == "__main__":
    main()
