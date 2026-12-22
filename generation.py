import json
from time import perf_counter
import numpy as np
import pandas as pd
import streamlit as st
import psycopg
from psycopg import sql
from sqlalchemy import inspect, text, select, Table, MetaData, Integer, func
from performance import show_results
from generator import TableGenerator, modes, NUMBER, COPULA, INDEPENDENT
from sqlalchemy.exc import SQLAlchemyError


def source_layout(conn):
    info = inspect(conn)
    layout = {}
    for name in sorted(info.get_table_names(schema="source")):
        table = Table(name, MetaData(), schema="source", autoload_with=conn, resolve_fks=False)
        layout[name] = (table, conn.scalar(select(func.count()).select_from(table)))
    return layout


def validate_data(conn, layout, sizes, settings):
    info = inspect(conn)
    if not sizes or not set(sizes) <= layout.keys():
        raise ValueError("Проверьте выбор исходных таблиц.")
    parents = {}
    for name, count in sizes.items():
        table, original = layout[name]
        if not original or count < 1:
            raise ValueError(f"Для {name} нужны исходные строки и положительный размер.")
        keys = list(table.primary_key)
        if len(keys) > 1 or (keys and not isinstance(keys[0].type, Integer)):
            raise ValueError(f"{name} требует простого целочисленного первичного ключа.")
        parents[name] = {}
        for fk in info.get_foreign_keys(name, schema="source", postgresql_ignore_search_path=True):
            parent = fk["referred_table"]
            if parent not in sizes or fk["referred_schema"] != "source":
                raise ValueError(f"Добавьте родительскую таблицу {parent} для {name}.")
            if len(fk["constrained_columns"]) != 1 or fk["referred_columns"] != list(layout[parent][0].primary_key.columns.keys()):
                raise ValueError("Поддерживаются одиночные ссылки на первичный ключ.")
            col = fk["constrained_columns"][0]
            if table.c[col].primary_key or col in parents[name]:
                raise ValueError("Общие первичные и внешние ключи пока не поддерживаются.")
            parents[name][col] = parent
        if sum(v==NUMBER for v in settings[name].values()) > 40:
            raise ValueError("Выберите не более 40 числовых признаков на таблицу.")
        for col in table.columns:
            if not col.primary_key and not col.foreign_keys:
                if settings[name].get(col.name) not in modes(col):
                    raise ValueError(f"Проверьте способ генерации {name}.{col.name}.")

    order = []
    while len(order) < len(sizes):
        ready = [n for n in sizes if n not in order and set(parents[n].values()) <= set(order)]
        if not ready:
            raise ValueError("В выбранных таблицах есть циклические связи.")
        order.extend(sorted(ready))
    return order, parents


def save_data(cur, table, generator, count, checks):
    source = sql.Identifier("source", table.name)
    dest = sql.Identifier("synthetic", table.name)
    cur.execute(sql.SQL("create table {} (like {} including constraints including indexes)").format(dest, source))
    cur.execute(sql.SQL("create temp table gen_batch (like {}) on commit drop").format(source))
    conditions = [sql.SQL("({}) is not false").format(sql.SQL(expr)) for expr in checks]
    condition = sql.SQL(" and ").join(conditions) if checks else sql.SQL("true")
    insert = sql.SQL("insert into {} select * from pg_temp.gen_batch where {}").format(dest, condition)
    saved = attempted = 0
    while saved < count:
        size = min(5000, count - saved)
        cur.execute("truncate pg_temp.gen_batch")
        with cur.copy("copy pg_temp.gen_batch from stdin") as stream:
            for row in generator.batch(attempted + 1, size):
                stream.write_row(row)
        cur.execute(insert)
        saved += cur.rowcount
        attempted += size
        if attempted > count * 10 + 100 and saved < count:
            raise ValueError(f"{table.name}: слишком много строк отклонено ограничениями CHECK.")
    cur.execute("drop table pg_temp.gen_batch")
    cur.execute(sql.SQL("select count(*) from {}").format(dest))
    if cur.fetchone()[0] != count:
        raise ValueError(f"Ошибка проверки числа строк в {table.name}.")
    return attempted - saved


def quality(conn, table_id, names):
    conn.execute(text("call service.calculate_quality(:tid,cast(:cols as text[]))"),
                 {"tid":table_id,"cols":names})
    query = text("""
        select t.table_name as "Таблица", q.column_name as "Признак",
               coalesce(q.second_column,'') as "Второй признак", q.metric_name as "Метрика",
               q.original_value as "Исходное", q.generated_value as "Полученное"
        from service.quality_results q join service.experiment_tables t on t.id=q.experiment_table_id
        where t.id=:tid order by q.id
    """)
    return [dict(row) for row in conn.execute(query,{"tid":table_id}).mappings()]


def generate(engine, sizes, settings, method, seed, previous, replace=False):
    if previous and not replace:
        raise ValueError("Подтвердите замену предыдущего набора.")
    if method not in (COPULA, INDEPENDENT):
        raise ValueError("Неизвестный метод.")
    if not isinstance(seed, int) or not 0 <= seed <= 2147483647:
        raise ValueError("Начальное число должно быть от 0 до 2147483647.")
    result, measurements, keys = [], [], {}
    with engine.begin() as conn:
        conn.exec_driver_sql("set local lock_timeout = '5s'")
        conn.exec_driver_sql("select pg_advisory_xact_lock(931752)")
        if conn.exec_driver_sql("select current_database()").scalar_one() != "synthetic_data_db":
            raise ValueError("Проверьте рабочую базу данных.")
        info = inspect(conn)
        if sorted(info.get_table_names(schema="synthetic")) != sorted(previous):
            raise ValueError("Состав synthetic изменился. Обновите страницу.")
        layout = source_layout(conn)
        order, parents = validate_data(conn, layout, sizes, settings)
        start = perf_counter()
        with conn.connection.driver_connection.cursor() as cur:
            if previous:
                old = [sql.Identifier("synthetic", n) for n in previous]
                cur.execute(sql.SQL("drop table ") + sql.SQL(", ").join(old))
            for i, name in enumerate(order):
                table, original = layout[name]
                cur.execute(sql.SQL("lock table {} in share mode").format(sql.Identifier("source", name)))
                sort_columns = list(table.primary_key.columns) or list(table.columns)
                query = select(table).order_by(*sort_columns)
                data = pd.DataFrame(conn.execute(query).tuples().all(), columns=table.c.keys(), dtype=object)
                if len(data) != original:
                    raise ValueError("Исходные данные изменились. Повторите запуск.")
                refs = {c: keys[parent] for c, parent in parents[name].items()}
                model = TableGenerator(table, data, settings[name], refs, method, seed+i)
                checks = [item["sqltext"] for item in info.get_check_constraints(name, schema="source")]
                rejected = save_data(cur, table, model, sizes[name], checks)
                if len(table.primary_key):
                    pk = list(table.primary_key)[0].name
                    cur.execute(sql.SQL("select {} from {} order by 1").format(
                        sql.Identifier(pk), sql.Identifier("synthetic", name)))
                    keys[name] = np.fromiter((r[0] for r in cur), dtype=np.int64)
                for col, parent in parents[name].items():
                    pk = list(layout[parent][0].primary_key)[0].name
                    cur.execute(sql.SQL("alter table {} add foreign key ({}) references {} ({})").format(
                        sql.Identifier("synthetic",name), sql.Identifier(col),
                        sql.Identifier("synthetic",parent), sql.Identifier(pk)))
                result.append({"Таблица":name, "Исходных":original,
                               "Создано":sizes[name], "Отклонено CHECK":rejected})

        seconds = round(perf_counter()-start, 3)
        exp = conn.scalar(text("""
            insert into service.experiments
            (source_database, source_schema, generation_method, generation_time,
             generation_seed, generation_settings)
            values (current_database(), 'source', :method, :seconds, :seed, cast(:settings as jsonb)) returning id
        """), dict(method=method, seconds=seconds, seed=seed,
                 settings=json.dumps({"order":order,"modes":settings},ensure_ascii=False)))
        for name in order:
            table, original = layout[name]
            tid = conn.scalar(text("""
                insert into service.experiment_tables
                (experiment_id, table_name, original_count, generated_count, source_oid, synthetic_oid)
                values (:exp, :name, :original, :size,
                    to_regclass(format('source.%I',cast(:name as text)))::oid::bigint,
                    to_regclass(format('synthetic.%I',cast(:name as text)))::oid::bigint) returning id
            """), dict(exp=exp, name=name, original=original, size=sizes[name]))
            names = [c for c, mode in settings[name].items() if mode == NUMBER]
            measurements.extend(quality(conn, tid, names))
    return exp, seconds, result, measurements


LABELS = {"mean": "Среднее", "median": "Медиана", "stddev": "Станд. отклонение",
          "variance": "Дисперсия", "min": "Минимум", "max": "Максимум",
          "missing_count": "Пропуски, строк", "correlation": "Корреляция"}


def quality_view(records):
    if not records:
        st.info("Нет числовых признаков для сравнения.")
        return
    data = pd.DataFrame(records)
    for col in ["Исходное", "Полученное"]:
        data[col] = pd.to_numeric(data[col], errors="coerce")
    data["Отклонение |Δ|"] = (data["Исходное"] - data["Полученное"]).abs()
    mask = data["Метрика"] == "correlation"
    data["Метрика"] = data["Метрика"].replace(LABELS)
    if mask.any():
        st.subheader("Корреляции Пирсона")
        st.dataframe(data[mask].drop(columns="Метрика").round(5),
                     hide_index=True, width="stretch")
        st.caption("Чем ближе абсолютное отклонение к нулю, тем точнее сохранена связь. "
                   "Для постоянного признака коэффициент не определён.")
    with st.expander("Статистика по столбцам", expanded=not mask.any()):
        st.dataframe(data[~mask].drop(columns="Второй признак").round(5),
                     hide_index=True, width="stretch")


def show_report(report):
    exp, seconds, results, measurements = report
    st.success(f"Эксперимент №{exp} сохранён. Генерация и запись заняли {seconds:.3f} с.")
    st.dataframe(results, hide_index=True, width="stretch")
    quality_view(measurements)
    if st.button("Настроить следующий запуск"):
        st.session_state.pop("generation_report")
        st.rerun()


def generation_page(engine):
    if "generation_report" in st.session_state:
        show_report(st.session_state.generation_report)
        return
    with engine.connect() as conn:
        layout = source_layout(conn)
        old = sorted(inspect(conn).get_table_names(schema="synthetic"))
    if not layout:
        st.info("Сначала импортируйте данные.")
        return
    method = st.radio("Метод генерации", [COPULA, INDEPENDENT], horizontal=True)
    if method == COPULA:
        st.caption("Совместная генерация числовых признаков каждой таблицы на основе их рангов.")
    else:
        st.caption("Каждый признак генерируется отдельно по своему распределению.")
    chosen = st.multiselect("Таблицы из source", list(layout), default=list(layout))
    if not chosen:
        st.info("Выберите хотя бы одну таблицу.")
        return
    st.subheader("Объём данных")
    left, right = st.columns(2)
    multiplier = left.selectbox("Множитель для всех таблиц", [1, 2, 5, 10, 50, 100],
                                format_func=lambda x: f"× {x}")
    seed = right.number_input("Начальное число (seed)", 0, 2147483647, 42,
                              help="Для сравнения запусков можно оставить 42.")
    sizes, settings = {}, {}
    invalid = False
    for name in chosen:
        table, count = layout[name]
        sizes[name] = st.number_input(f"{name} · исходных строк {count:,}".replace(",", " "),
                         min_value=1, value=max(1, count*multiplier),
                         key=f"gen_count_{name}_{count}_{multiplier}")
        settings[name] = {}
        with st.expander(f"Способы генерации · {name}"):
            for col in table.columns:
                if col.primary_key or col.foreign_keys:
                    role = "новый идентификатор" if col.primary_key else "ссылка на новую строку"
                    st.text(f"{col.name} — {role}")
                    continue
                choices = modes(col)
                if not choices:
                    st.error(f"Тип {col.name} ({col.type}) пока не поддерживается.")
                    invalid = True
                elif len(choices) == 1:
                    settings[name][col.name] = choices[0]
                    st.text(f"{col.name} — {choices[0]}")
                else:
                    settings[name][col.name] = st.selectbox(
                        f"{col.name} · {col.type}", choices, key=repr(("mode", name, col.name)))
    st.metric("Всего новых строк", f"{sum(sizes.values()):,}".replace(",", " "))
    st.caption("Категории и даты выбираются из исходных значений. Для личных данных "
               "выберите ФИО или новый текст. Генерация не гарантирует анонимность. "
               "Внешние ключи выбираются из новых идентификаторов, без моделирования "
               "зависимостей между таблицами.")
    confirmed = False
    if old:
        st.warning("При успешном запуске будут заменены все перечисленные таблицы synthetic. "
                   "История измерений останется в service.")
        st.code(", ".join(old), language=None)
        confirmed = st.checkbox("Разрешаю заменить эти таблицы", key=repr(("replace_gen",old)))
    if st.button("Сгенерировать данные", type="primary",
                 disabled=invalid or (bool(old) and not confirmed)):
        try:
            with st.spinner("Создаём строки, проверяем ключи и вычисляем статистику…"):
                report = generate(engine, sizes, settings, method, seed, old, confirmed)
        except ValueError as exc:
            st.error(str(exc))
        except (SQLAlchemyError, psycopg.Error, OverflowError) as exc:
            code = getattr(getattr(exc, "orig", exc), "sqlstate", None)
            message = {"23505":"Нарушена уникальность. Для уникального текста выберите «Новый текст».",
                       "23514":"Нарушено ограничение CHECK.",
                       "22003":"Число выходит за допустимые границы типа.",
                       "55P03":"Закройте транзакции, блокирующие таблицы.",
                       "2BP01":"От таблиц synthetic зависят другие объекты."}
            st.error(message.get(code, "Проверьте типы, ограничения и права на схемы.") +
                     (f" Код PostgreSQL {code}." if code else ""))
        else:
            st.session_state.generation_report = report
            st.rerun()
        st.info("Изменения отменены. Предыдущий набор сохранён.")


def history_page(engine):
    with engine.connect() as conn:
        runs = pd.read_sql(text("""
            select id, created_at, generation_method, generation_time
            from service.experiments order by id desc
        """), conn)
        if runs.empty:
            st.info("Запустите генерацию, чтобы сохранить первый эксперимент.")
            return
        labels = {r.id: f"№{r.id} · {r.generation_method} · {r.created_at:%d.%m.%Y %H:%M:%S}"
                  for r in runs.itertuples()}
        selected = st.selectbox("Эксперимент", list(labels), format_func=labels.get)
        st.caption(f"Время генерации и записи — {runs.loc[runs.id==selected, 'generation_time'].iloc[0]:.3f} с. "
                   "Сохраняются показатели. В synthetic находится только последний набор.")
        config = conn.execute(text("""
            select generation_seed, generation_settings from service.experiments where id=:id
        """), {"id":int(selected)}).one()
        if config.generation_seed is None:
            st.caption("Для этого запуска seed и настройки не записывались.")
        else:
            st.caption(f"Начальное число (seed) — {config.generation_seed}")
            with st.expander("Настройки генерации"):
                st.json(config.generation_settings)
        sizes = pd.read_sql(text("""
            select table_name, original_count, generated_count
            from service.experiment_tables where experiment_id=:id order by table_name
        """), conn, params={"id": selected})
        sizes.columns = ["Таблица","Исходных","Создано"]
        st.dataframe(sizes, hide_index=True, width="stretch")
        rows = pd.read_sql(text("""
            select t.table_name, q.column_name, q.second_column, q.metric_name,
                   q.original_value, q.generated_value
            from service.quality_results q
            join service.experiment_tables t on t.id=q.experiment_table_id
            where t.experiment_id=:id order by t.table_name, q.id
        """), conn, params={"id":selected})
    rows.columns = ["Таблица","Признак","Второй признак","Метрика","Исходное","Полученное"]
    quality_view(rows.to_dict("records"))
    show_results(engine, selected)

    if selected != max(labels):
        with st.expander("Удаление из истории"):
            st.warning(f"Будут удалены все показатели и замеры эксперимента №{selected}. Отменить это действие нельзя.")
            confirmed = st.checkbox(f"Подтверждаю удаление эксперимента №{selected}", key=f"confirm_{selected}")
            if st.button(f"Удалить эксперимент №{selected}", disabled=not confirmed, key=f"delete_{selected}") and confirmed:
                with engine.begin() as conn:
                    conn.exec_driver_sql("set local lock_timeout='5s'")
                    conn.execute(text("call service.delete_experiment(:id)"), {"id": int(selected)})
                st.rerun()
    else:
        st.caption("Последний эксперимент защищён от удаления.")
