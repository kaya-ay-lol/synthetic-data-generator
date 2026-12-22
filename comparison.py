import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


def fetch(conn, query, **params):
    return conn.execute(text(query), params).mappings().all()


def experiments(conn):
    return fetch(conn, """
        select e.id, e.generation_method, e.created_at,
               exists(select 1 from service.performance_results p
                      where p.experiment_id=e.id) as measured
        from service.experiments e order by e.id desc
    """)


def load_run(conn, number):
    summary = fetch(conn, """
        select s.*, g.correlations_count, g.max_error, g.min_error
        from service.get_experiment_statistics(:id) s
        left join service.generation_comparison g on g.experiment_id=:id
    """, id=number)
    if not summary:
        raise ValueError(f"В эксперименте №{number} нет зарегистрированных таблиц.")

    tables = fetch(conn, """
        select t.table_name, t.original_count, t.generated_count,
               q.correlations_count, q.mae, q.max_error, q.min_error
        from service.experiment_tables t
        left join lateral service.get_table_quality(t.experiment_id, t.table_name) q on true
        where t.experiment_id=:id
        order by t.table_name
    """, id=number)

    pairs = fetch(conn, """
        select t.table_name, q.column_name, q.second_column, q.original_value, q.generated_value
        from service.experiment_tables t
        join service.quality_results q on q.experiment_table_id=t.id
        where t.experiment_id=:id and q.metric_name='correlation'
        order by t.table_name, q.id
    """, id=number)
    times = fetch(conn, """
        select v.query_name,v.original_time,v.generated_time,v.coefficient,v.repetitions,v.measured_at
        from service.performance_comparison v
        where v.experiment_id=:id order by v.query_name
    """, id=number)
    return dict(number=number, summary=summary[0], tables=tables, pairs=pairs, times=times)


def choose(runs):
    labels = {}
    measured = []
    for r in runs:
        label = f"№{r.id} · {r.generation_method} · {r.created_at:%d.%m %H:%M}"
        if r.measured:
            label += " · есть замеры"
            measured.append(r.id)
        labels[r.id] = label
    ids = list(labels)
    if len(measured) >= 2:
        first, second = measured[1], measured[0]
    else:
        first, second = ids[1], ids[0]
    left, right = st.columns(2)
    a = left.selectbox("Первый эксперимент", ids, index=ids.index(first), format_func=labels.get)
    others = [i for i in ids if i != a]
    b = right.selectbox("Второй эксперимент", others,
                        index=others.index(second) if second in others else 0,
                        format_func=labels.get)
    return a,b


def label(run):
    return f"№{run['number']} · {run['summary'].generation_method}"


def bars(rows, title):
    if not rows:
        return
    data = pd.DataFrame(rows, columns=["Показатель","Эксперимент","Значение"])
    chart = alt.Chart(data).mark_bar(cornerRadiusEnd=3).encode(
        x=alt.X("Значение:Q", title=title, scale=alt.Scale(zero=True)),
        y=alt.Y("Показатель:N", sort=None, title=None, axis=alt.Axis(labelLimit=300)),
        yOffset=alt.YOffset("Эксперимент:N",sort=None),
        color=alt.Color("Эксперимент:N", title=None, sort=None,
                        scale=alt.Scale(range=["#239D94","#EA973B"]),
                        legend=alt.Legend(orient="top", labelLimit=400)),
        tooltip=["Показатель:N","Эксперимент:N",alt.Tooltip("Значение:Q",format=".5g")])
    st.altair_chart(chart.properties(height=max(100, 52*data["Показатель"].nunique())),
                    width="stretch")


def overview(a,b,summary):
    same_size = summary.same_size
    same_pairs = summary.same_pairs
    if not same_size:
        st.warning("Состав таблиц или число строк различаются. Время зависит и от объёма данных. "
                   "Сводные проценты для разных объёмов не рассчитываются.")
    if not same_pairs:
        st.warning("Наборы пар с вычисленной корреляцией или исходные коэффициенты различаются. "
                   "Сравните отдельные признаки в детализации.")
    st.subheader("Итоги генерации")
    rows = []
    for run in (a,b):
        s = run["summary"]
        rows.append({"Эксперимент":label(run), "Таблиц":s.tables_count,
                     "Исходных строк":int(s.total_original), "Создано":int(s.total_generated),
                     "Время, с":float(s.generation_time), "Пар":s.correlations_count or 0,
                     "MAE":float(s.mae) if s.mae is not None else None,
                     "Макс. ошибка":float(s.max_error) if s.max_error is not None else None})
    st.dataframe(rows, hide_index=True, width="stretch")
    if same_size:
        time_change = summary.time_delta
        if same_pairs and a["summary"].correlations_count:
            best, other = sorted([a, b], key=lambda run: run["summary"].mae)
            low, high = best["summary"].mae, other["summary"].mae
            if low == high:
                st.info("Средние ошибки совпадают с точностью до четырёх знаков.")
            else:
                reduction = summary.reduction
                st.info(f"В эксперименте №{best['number']} ошибка MAE на {reduction:.2f}% ниже, "
                        f"чем в №{other['number']} ({low:.4f} и {high:.4f}).")
        if time_change is not None:
            st.write(f"Время генерации №{b['number']} относительно №{a['number']} — {time_change:+.2f}%.")
    st.caption("MAE — среднее абсолютное отклонение коэффициентов Пирсона по парам признаков. "
               "Меньшее значение означает более точное сохранение связей. Проценты основаны "
               "на округлённых показателях представления. Одинаковый размер не гарантирует одинаковый источник.")
    with st.expander("Объёмы по таблицам"):
        st.dataframe([{"Запуск":label(run),"Таблица":t.table_name,"Исходных":t.original_count,
                       "Создано":t.generated_count} for run in (a,b) for t in run["tables"]],
                     hide_index=True,width="stretch")
    return same_size


def quality(a,b):
    st.subheader("Ошибка сохранения корреляций")
    rows, chart = [], []
    for run in (a,b):
        for t in run["tables"]:
            rows.append({"Запуск":label(run), "Таблица":t.table_name,
                         "Пар":t.correlations_count or 0, "MAE":t.mae,
                         "Мин. ошибка":t.min_error,"Макс. ошибка":t.max_error})
            if t.mae is not None:
                chart.append((t.table_name,label(run),float(t.mae)))
    if chart:
        bars(chart,"Средняя абсолютная ошибка (MAE)")
    else:
        st.info("Для этих запусков нет вычисленных корреляций.")
    detail = pd.DataFrame(rows)
    for field in ["MAE","Мин. ошибка","Макс. ошибка"]:
        detail[field] = pd.to_numeric(detail[field],errors="coerce")
    st.dataframe(detail,width="stretch",hide_index=True)
    st.caption("Пустая ячейка означает, что показатель не определён. Она не равна нулю.")
    with st.expander("Коэффициенты по парам признаков"):
        details = [{"Запуск":label(run),"Таблица":p.table_name, "Признак":p.column_name,
                    "Второй признак":p.second_column,"Исходное":p.original_value,
                    "Полученное":p.generated_value}
                   for run in (a,b) for p in run["pairs"]]
        if details:
            frame = pd.DataFrame(details)
            for key in ["Исходное","Полученное"]:
                frame[key] = pd.to_numeric(frame[key],errors="coerce")
            frame["Отклонение"] = (frame["Исходное"]-frame["Полученное"]).abs()
            st.dataframe(frame.round(5),hide_index=True,width="stretch")
        else:
            st.caption("Нет сохранённых пар.")


def performance(a,b,same_size,common):
    st.subheader("Время выполнения SQL-запросов")
    for run in (a,b):
        if not run["times"]:
            st.info(f"Для эксперимента №{run['number']} измерения не сохранены.")
    if len(common) != len(a["times"]) or len(common) != len(b["times"]):
        st.caption(f"Совпало запросов — {len(common)}. Для сравнения должны совпасть название, "
                   "текст SQL и число повторений. Неоднозначные названия пропускаются.")
    if common:
        rows, chart = [], []
        for item in common:
            row={"Запрос":item.title, "Повторов":item.reps}
            for run,ms in [(a,item.ms_a),(b,item.ms_b)]:
                row[f"№{run['number']}, мс"]=float(ms)
                chart.append((item.title,label(run),float(ms)))
            if same_size:
                row["Изменение, %"]=float(item.change_pct) if item.change_pct is not None else None
            rows.append(row)
        totals = [common[0].total_a,common[0].total_b]
        st.write(f"Сумма средних времён для {len(common)} общих запросов")
        cols = st.columns(2)
        for col,run,total in zip(cols,(a,b),totals):
            col.metric(label(run),f"{total:.3f} мс")
        if same_size and totals[0]:
            st.caption(f"Второй запуск относительно первого — {common[0].total_pct:+.2f}%. "
                       "Положительное изменение означает увеличение времени.")
        st.dataframe(rows,hide_index=True,width="stretch")
        start = 0
        if len(common)>12:
            start = st.selectbox("Запросы на диаграмме",range(0,len(common),12),
                                 format_func=lambda i:f"{i+1}–{min(i+12,len(common))}")
        bars(chart[2*start:2*(start+12)],"Среднее время на synthetic, мс")
    elif a["times"] and b["times"]:
        st.info("Нет сопоставимых замеров. Все сохранённые значения доступны ниже.")
    if a["times"] or b["times"]:
        with st.expander("Все измерения на source и synthetic",expanded=not common):
            st.dataframe([{"Запуск":label(run),"Запрос":t.query_name,
                           "source, мс":float(t.original_time),"synthetic, мс":float(t.generated_time),
                           "Коэффициент":float(t.coefficient) if t.coefficient is not None else None,
                           "Повторов":t.repetitions} for run in (a,b) for t in run["times"]],
                         hide_index=True,width="stretch")


def comparison_page(engine):
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("set transaction isolation level repeatable read, read only")
            runs = experiments(conn)
            if len(runs)<2:
                st.info("Для сравнения нужны два сохранённых эксперимента.")
                return
            first,second = choose(runs)
            a,b = load_run(conn,first),load_run(conn,second)
            summary = fetch(conn,"select * from service.compare_experiments(:a,:b)",a=first,b=second)[0]
            common = fetch(conn,"select * from service.compare_performance(:a,:b)",a=first,b=second)
    except SQLAlchemyError as exc:
        if getattr(exc.orig,"sqlstate",None) in ("42883","42P01"):
            st.error("Проверьте наличие двух представлений и функций в схеме service. "
                     "Их определения есть в файле update.sql.")
            return
        raise
    same_size = overview(a,b,summary)
    tabs = st.tabs(["Качество генерации","Производительность БД"])
    with tabs[0]:
        quality(a,b)
    with tabs[1]:
        performance(a,b,same_size,common)
