import os
from dotenv import load_dotenv
from sqlalchemy import create_engine, URL, inspect, MetaData, Table, Column, ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint, select, func
from sqlalchemy.schema import AddConstraint, CreateTable
from sqlalchemy.pool import NullPool
from sqlalchemy.dialects import postgresql as pg


load_dotenv()

def get_engine():
    required = ("DB_NAME","DB_HOST","DB_PORT","DB_USER")
    missing = [key for key in required if not os.getenv(key, "").strip()]
    if missing:
        raise ValueError("Проверьте .env рядом с database.py. Не указаны " + ", ".join(missing))
    try:
        port = int(os.environ["DB_PORT"])
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise ValueError("В .env укажите DB_PORT целым числом от 1 до 65535.") from None
    if os.environ["DB_NAME"] != "synthetic_data_db":
        raise ValueError("Для рабочей базы укажите DB_NAME=synthetic_data_db в .env.")
    url = URL.create(
        drivername="postgresql+psycopg",
        username=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        host=os.getenv("DB_HOST"),
        port=port,
        database=os.getenv("DB_NAME")
    )

    return create_engine(url)

def connect_source(host, port, database, user, password, verify_tls=False):
    url = URL.create("postgresql+psycopg", username=user, password=password,
                     host=host, port=port, database=database)
    options = {"connect_timeout": 6, "options": "-c default_transaction_read_only=on",
               "sslmode": "verify-full" if verify_tls else "prefer"}
    return create_engine(url, connect_args=options, poolclass=NullPool, hide_parameters=True)


def schemas(engine):
    return sorted(s for s in inspect(engine).get_schema_names()
                  if not s.startswith("pg_") and s != "information_schema")


def tables(engine, schema):
    return sorted(inspect(engine).get_table_names(schema=schema))


def dependencies(info, schema, selected):
    available = set(info.get_table_names(schema=schema))
    pending = list(selected)
    links = {}
    while pending:
        name = pending.pop()
        if name in links:
            continue
        if name not in available:
            raise ValueError(f"Таблица {name} недоступна.")
        links[name] = info.get_foreign_keys(name, schema=schema,
                                            postgresql_ignore_search_path=True)
        for key in links[name]:
            parent = key["referred_table"]
            if key["referred_schema"] != schema:
                raise ValueError(f"{name} ссылается на {parent} в другой схеме. "
                                 "Поддерживаются связи внутри одной схемы.")
            pending.append(parent)
    return links


def preview(engine, schema, selected):
    with engine.connect() as conn:
        return sorted(dependencies(inspect(conn), schema, selected))


ALLOWED = (pg.SMALLINT, pg.INTEGER, pg.BIGINT, pg.NUMERIC, pg.REAL,
           pg.DOUBLE_PRECISION, pg.FLOAT, pg.VARCHAR, pg.CHAR, pg.TEXT,
           pg.BOOLEAN, pg.DATE, pg.TIME, pg.TIMESTAMP, pg.UUID, pg.BYTEA)


def describe(info, schema, links):
    original = MetaData(schema=schema)
    target = MetaData(schema="source")
    pairs = {}
    for name in sorted(links):
        pk = info.get_pk_constraint(name, schema=schema)["constrained_columns"]
        src = Table(name, original)
        dst = Table(name, target)
        for field in info.get_columns(name, schema=schema):
            col, dtype = field["name"], field["type"]
            if type(dtype) not in ALLOWED:
                raise ValueError(f"Тип {name}.{col} ({dtype}) пока не поддерживается.")
            src.append_column(Column(col, dtype))
            dst.append_column(Column(col, dtype, nullable=field["nullable"],
                                     autoincrement=False))
        if pk:
            dst.append_constraint(PrimaryKeyConstraint(*(dst.c[c] for c in pk)))
        for unique in info.get_unique_constraints(name, schema=schema):
            dst.append_constraint(UniqueConstraint(
                *(dst.c[c] for c in unique["column_names"])))
        pairs[name] = (src, dst)
    return pairs


def copy_data(reader, writer, src, dst):
    total = reader.scalar(select(func.count()).select_from(src))
    with reader.execute(select(src).execution_options(yield_per=2000)) as rows:
        for batch in rows.mappings().partitions(2000):
            writer.execute(dst.insert(), [dict(row) for row in batch])
    copied = writer.scalar(select(func.count()).select_from(dst))
    if total != copied:
        raise ValueError(f"Не совпало количество строк в {src.name}.")
    return {"Таблица": src.name, "В источнике": total, "В source": copied}


def add_keys(writer, pairs, links):
    for name, keys in links.items():
        table = pairs[name][1]
        for key in keys:
            parent = pairs[key["referred_table"]][1]
            fk = ForeignKeyConstraint(
                [table.c[c] for c in key["constrained_columns"]],
                [parent.c[c] for c in key["referred_columns"]])
            table.append_constraint(fk)
            writer.execute(AddConstraint(fk))


def import_tables(source, target, schema, selected, approved, previous, replace=False):
    if not selected or (schema == "source" and source.url.database == target.url.database):
        raise ValueError("Выберите таблицы вне рабочей схемы source.")
    if previous and not replace:
        raise ValueError("Подтвердите замену таблиц в source.")
    results = []
    with source.connect() as reader, target.begin() as writer:
        reader.exec_driver_sql("set transaction isolation level repeatable read, read only")
        writer.exec_driver_sql("set local lock_timeout = '5s'")
        if writer.exec_driver_sql("select current_database()").scalar_one() != "synthetic_data_db":
            raise ValueError("Проверьте DB_NAME в .env. Нужна база synthetic_data_db.")
        writer.exec_driver_sql("select pg_advisory_xact_lock(931752)")
        if tables(writer, "source") != sorted(previous):
            raise ValueError("Состав source изменился. Обновите список и повторите импорт.")
        info = inspect(reader)
        links = dependencies(info, schema, selected)
        if sorted(links) != sorted(approved):
            raise ValueError("Состав связанных таблиц изменился. Обновите список.")
        pairs = describe(info, schema, links)
        quote = writer.dialect.identifier_preparer.quote_identifier
        if previous:
            names = ", ".join("source." + quote(n) for n in previous)
            writer.exec_driver_sql("drop table " + names)
        for src, dst in pairs.values():
            if source is target and schema == "demo":
                name = quote(src.name)
                writer.exec_driver_sql(
                    f"create table source.{name} (like demo.{name} including constraints)"
                )
                for constraint in dst.constraints:
                    if isinstance(constraint, (PrimaryKeyConstraint, UniqueConstraint)) and constraint.columns:
                        writer.execute(AddConstraint(constraint))
            else:
                writer.execute(CreateTable(dst))
            results.append(copy_data(reader, writer, src, dst))
        add_keys(writer, pairs, links)
    return results
