"""一次性探查脚本：列出市场相关表结构与行数。"""
from sqlalchemy import text

from app.db.session import engine


def main() -> None:
    with engine.connect() as conn:
        tables = conn.execute(text(
            "select table_name from information_schema.tables "
            "where table_schema = database() and table_name like '%market%' order by table_name"
        )).fetchall()
        print("市场相关表:", [row[0] for row in tables])
        for (name,) in tables:
            columns = conn.execute(text(
                "select column_name, column_type, is_nullable from information_schema.columns "
                "where table_schema = database() and table_name = :t order by ordinal_position"
            ), {"t": name}).fetchall()
            count = conn.execute(text(f"select count(*) from `{name}`")).fetchone()[0]
            print(f"\n== {name} (rows={count})")
            for column in columns:
                print("   ", column[0], column[1], "NULL" if column[2] == "YES" else "NOT NULL")


if __name__ == "__main__":
    main()
