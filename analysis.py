import pandas as pd
import math
import altair as alt
import streamlit as st
from sqlalchemy import MetaData, Table, func, select, inspect, text


def describe(conn, name):
    table = Table(name, MetaData(), schema="source", autoload_with=conn,
                  resolve_fks=False)
    keys, numbers, categories, fields = [], [], [], []
    for row in conn.execute(text("select * from service.get_table_structure(:t)"), {"t":name}):
        roles = [role for role, flag in [("PK",row.pk),("FK",row.fk)] if flag]
        if roles:
            keys.append(row.col)
        elif row.kind == "number":
            numbers.append(row.col)
        elif row.kind == "category":
            categories.append(row.col)
        fields.append({"Столбец":row.col, "Тип":row.dtype, "Ключ":", ".join(roles) or "—",
                       "Допускает NULL":"Да" if row.nullable else "Нет"})
    total = conn.scalar(select(func.count()).select_from(table))
    return table, total, fields, keys, numbers, categories


def read_page(conn, table, page, size):
    query = select(table)
    if len(table.primary_key):
        query = query.order_by(*table.primary_key.columns)
    query = query.limit(size).offset((page - 1) * size)
    return pd.read_sql(query, conn)


def statistics(conn, table, names):
    query = text("""
        select c as "Столбец", n as "Значений", missing_count as "Пропусков",
               lo as "Мин.",hi as "Макс.",avg_val as "Среднее",median_val as "Медиана",
               sd as "Станд. откл.",variance_val as "Дисперсия"
        from unnest(cast(:names as text[])) with ordinality as cols(c,i)
        cross join lateral service.get_column_statistics('source',:t,c) order by i
    """)
    return [dict(r) for r in conn.execute(query,{"t":table.name,"names":names}).mappings()]


def histogram(conn, col, low, high, bins):
    query = text("select * from service.get_histogram(:t,:c,:lo,:hi,:n)")
    rows = conn.execute(query,dict(t=col.table.name,c=col.name,lo=low,hi=high,n=bins))
    return pd.DataFrame(rows.all(), columns=["От","До","Строк"])


def frequencies(conn, col, page, size):
    query = text("select * from service.get_category_distribution(:t,:c,:p,:n)")
    rows = conn.execute(query,dict(t=col.table.name,c=col.name,p=page,n=size)).all()
    frame = pd.DataFrame([r[:3] for r in rows], columns=["Значение","Количество","Доля, %"])
    return (rows[0].kinds, rows[0].filled, frame) if rows else (0,0,frame)


def correlations(conn, table, names):
    matrix = pd.DataFrame(index=names, columns=names, dtype=float)
    query = text("select * from service.get_correlations('source',:t,cast(:names as text[]))")
    for a,b,value in conn.execute(query,dict(t=table.name,names=names)):
        matrix.loc[a,b] = matrix.loc[b,a] = value
    return matrix


TEAL = "#219D90"


def number(n):
    return f"{n:,}".replace(",", " ")


def page_control(count, size, key):
    pages = max(1, math.ceil(count / size))
    if pages == 1:
        return 1
    return st.number_input(f"Страница из {number(pages)}", 1, pages, 1,
                           key=f"{key}_{pages}")


def browse(conn, table, total, fields):
    st.subheader("Записи")
    if total:
        if not len(table.primary_key):
            st.caption("В таблице нет первичного ключа. Порядок строк может меняться.")
        page = page_control(total, 50, "rows_" + table.name)
        st.dataframe(read_page(conn, table, page, 50), hide_index=True, width="stretch")
    else:
        st.info("В этой таблице нет строк.")
    st.subheader("Структура таблицы")
    st.caption("PK — первичный ключ · FK — внешний ключ")
    st.dataframe(fields, hide_index=True, width="stretch")


def numeric_view(conn, table, names):
    if not names:
        st.info("Числовых признаков нет.")
        return
    if len(names) > 12:
        names = st.multiselect("Числовые столбцы", names, default=names[:8],
                               max_selections=12, key="num_" + table.name)
        if not names:
            return
    rows = statistics(conn, table, names)
    df = pd.DataFrame(rows)
    for label in df.columns[3:]:
        df[label] = pd.to_numeric(df[label], errors="coerce").round(4)
    st.dataframe(df, hide_index=True, width="stretch")
    st.caption("Дисперсия и стандартное отклонение — выборочные. "
               "Для расчётов используются непустые значения.")
    st.subheader("Гистограмма")
    left, right = st.columns([2, 1])
    name = left.selectbox("Признак", names, key="hist_" + table.name)
    bins = right.slider("Интервалы", 5, 50, 20, 5)
    row = rows[names.index(name)]
    low, high = row["Мин."], row["Макс."]
    if low is None:
        st.info("Все значения пустые.")
        return
    if not all(math.isfinite(float(x)) for x in (low, high)):
        st.warning("В диапазоне есть бесконечные значения или NaN.")
        return
    if low == high:
        st.info(f"Во всех заполненных строках одно значение — {low}.")
        return
    data = histogram(conn, table.c[name], low, high, bins)
    chart = alt.Chart(data).mark_bar(color=TEAL, strokeWidth=0.5, stroke="#ffffff").encode(
        x=alt.X("От:Q", bin="binned", title=name, scale=alt.Scale(zero=False)),
        x2="До:Q", y=alt.Y("Строк:Q", title="Число строк"),
        tooltip=[alt.Tooltip("От:Q", format=".4g"), alt.Tooltip("До:Q", format=".4g"),
                 "Строк:Q"]).properties(height=300)
    st.altair_chart(chart, width="stretch")


def category_view(conn, table, names, total):
    if not names:
        st.info("Текстовых и логических признаков нет.")
        return
    name = st.selectbox("Категориальный признак", names, key="cat_" + table.name)
    col = table.c[name]
    unique, filled, data = frequencies(conn, col, 1, 20)
    st.caption(f"Уникальных значений — {number(unique)} · Пропусков — {number(total-filled)}. "
               "Доли рассчитаны по заполненным строкам.")
    if not filled:
        return
    if unique > 20:
        st.caption("На диаграмме показаны 20 самых частых значений. Остальные доступны в таблице.")
    chart = alt.Chart(data).mark_bar(color=TEAL, cornerRadiusEnd=4).encode(
        x=alt.X("Количество:Q", title="Число строк"),
        y=alt.Y("Значение:N", sort="-x", title=None),
        tooltip=["Значение:N", "Количество:Q", alt.Tooltip("Доля, %:Q", format=".2f")]
    ).properties(height=max(105, len(data)*27))
    st.altair_chart(chart, width="stretch")
    page = page_control(unique, 20, "catpage_" + table.name + name)
    if page > 1:
        _, _, data = frequencies(conn, col, page, 20)
    st.dataframe(data.round(2), hide_index=True, width="stretch")


def correlation_view(conn, table, names):
    if len(names) < 2:
        st.info("Для сравнения нужны как минимум два числовых признака.")
        return
    chosen = st.multiselect("Числовые признаки", names, default=names[:8],
                            max_selections=12, key="corr_" + table.name)
    if len(chosen) < 2:
        st.info("Выберите минимум два признака.")
        return
    matrix = correlations(conn, table, chosen)
    cells = pd.DataFrame([{"X": a, "Y": b, "r": matrix.loc[a,b],
                            "Текст": "—" if pd.isna(matrix.loc[a,b]) else f"{matrix.loc[a,b]:.3f}"}
                          for a in chosen for b in chosen])
    base = alt.Chart(cells).encode(
        x=alt.X("X:N", title=None, sort=chosen, axis=alt.Axis(labelAngle=-35)),
        y=alt.Y("Y:N", title=None, sort=chosen),
        tooltip=["X:N", "Y:N", alt.Tooltip("r:Q", format=".6f")])
    heat = base.mark_rect().encode(color=alt.condition(
        "isValid(datum.r)", alt.Color("r:Q", scale=alt.Scale(
            domain=[-1, 0, 1], range=["#a93d25", "#f1f4f4", "#00685f"])),
        alt.value("#dddddd")))
    labels = base.mark_text(fontSize=12).encode(text="Текст:N", color=alt.condition(
        "abs(datum.r)>0.6", alt.value("white"), alt.value("#142836")))
    st.altair_chart((heat + labels).properties(height=max(180, len(chosen)*54)), width="stretch")
    st.caption("Коэффициент Пирсона от −1 до 1. Для каждой пары берутся строки, "
               "где заполнены оба поля. Прочерк означает, что коэффициент не определён.")
    st.dataframe(matrix.round(6), width="stretch")


def workspace(engine, analysis):
    with engine.connect() as conn:
        conn.exec_driver_sql("set transaction isolation level repeatable read, read only")
        names = sorted(inspect(conn).get_table_names(schema="source"))
        if not names:
            st.info("Сначала загрузите таблицы в разделе «Импорт данных».")
            return
        key = "current_table"
        if st.session_state.get(key) not in names:
            st.session_state[key] = names[0]
        name = st.selectbox("Таблица в схеме source", names, key=key)
        table, total, fields, keys, numbers, categories = describe(conn, name)
        metrics = st.columns(3)
        metrics[0].metric("Строк", number(total))
        metrics[1].metric("Столбцов", len(fields))
        metrics[2].metric("Числовых признаков", len(numbers))
        if not analysis:
            browse(conn, table, total, fields)
            return
        if keys:
            st.caption("Из анализа исключены ключи " + ", ".join(keys))
        mode = st.radio("Раздел анализа", ["Числовые признаки", "Категории", "Корреляции"],
                        horizontal=True, label_visibility="collapsed")
        if mode == "Числовые признаки":
            numeric_view(conn, table, numbers)
        elif mode == "Категории":
            category_view(conn, table, categories, total)
        else:
            correlation_view(conn, table, numbers)
