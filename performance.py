from sqlalchemy import inspect, text
import pandas as pd
import altair as alt
import psycopg
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError


def catalog(conn, exp):
    groups = {}
    for group,title,template in conn.execute(text("select * from service.query_catalog(:id)"),{"id":exp}):
        groups.setdefault(group, []).append((title,template))
    return groups


def render(template, schema):
    if schema not in ("source", "synthetic"):
        raise ValueError("Неизвестная схема.")
    return template.replace("{schema}", schema)


def current_run(conn):
    if conn.exec_driver_sql("select current_database()").scalar_one() != "synthetic_data_db":
        raise ValueError("Проверьте DB_NAME в .env.")
    last = conn.exec_driver_sql("""
        select id, generation_method from service.experiments order by id desc limit 1
    """).first()
    if last is None:
        raise ValueError("Сначала выполните генерацию данных.")
    info = inspect(conn)
    rows = conn.execute(text("""
        select table_name, original_count, generated_count, source_oid, synthetic_oid
        from service.experiment_tables where experiment_id=:id order by table_name
    """), {"id":last.id}).all()
    names = [r[0] for r in rows]
    if not names or sorted(info.get_table_names(schema="synthetic")) != names:
        raise ValueError("Состав synthetic не совпадает с последним экспериментом. Повторите генерацию.")
    originals = set(info.get_table_names(schema="source"))
    token, sizes = [], []
    for name, before, after, old_src, old_dst in rows:
        if name not in originals:
            raise ValueError("После смены источника нужно заново выполнить генерацию.")
        src = info.get_table_oid(name, schema="source")
        dst = info.get_table_oid(name, schema="synthetic")
        if old_src is None or old_dst is None:
            raise ValueError("У запуска нет привязки к таблицам. История доступна. Для тестов создайте новый набор.")
        if (src, dst) != (old_src, old_dst):
            raise ValueError("После генерации таблицы были заменены. Создайте новый эксперимент.")
        def signature(schema):
            return [(c["name"],str(c["type"])) for c in info.get_columns(name, schema=schema)]
        if signature("source") != signature("synthetic"):
            raise ValueError(f"Различается структура таблицы {name}. Повторите генерацию.")
        token.append((name, src, dst))
        sizes.append({"Таблица":name, "source":before, "synthetic":after})

    return {"id":last.id, "method":last.generation_method, "sizes":sizes,
            "token":(last.id, tuple(token)),
            "groups":catalog(conn,last.id)}


def check_sizes(conn, sizes):
    quote = conn.dialect.identifier_preparer.quote_identifier
    with conn.connection.driver_connection.cursor() as cursor:
        for row in sizes:
            for schema in ("source","synthetic"):
                name = schema + "." + quote(row["Таблица"])
                cursor.execute(f"lock table {name} in share mode")
                cursor.execute(f"select count(*) from {name}")
                if cursor.fetchone()[0] != row[schema]:
                    raise ValueError(f"Число строк в {name} изменилось. Повторите генерацию.")
                cursor.execute(f"analyze {name}")


def query_id(conn, title, template):
    params = {"title":title, "template":template}
    existing = conn.scalar(text("""
        select id from service.test_queries
        where query_name=:title and query_text=:template order by id limit 1
    """), params)
    if existing is not None:
        return existing
    return conn.scalar(text("""
        insert into service.test_queries(query_name, query_text)
        values (:title, :template) returning id
    """), params)


def run_tests(engine, token, group, selected, repeats, overwrite=False, progress=None):
    if not selected or not 1 <= repeats <= 30:
        raise ValueError("Выберите запросы и от 1 до 30 повторений.")
    with engine.begin() as conn:
        conn.exec_driver_sql("set local lock_timeout='5s'")
        conn.exec_driver_sql("set local statement_timeout='60s'")
        conn.exec_driver_sql("select pg_advisory_xact_lock(931752)")
        current = current_run(conn)
        if current["token"] != token:
            raise ValueError("Набор изменился. Обновите страницу и проверьте выбор.")
        allowed = current["groups"].get(group, [])
        if any(pair not in allowed for pair in selected):
            raise ValueError("Изменился список доступных запросов.")
        exp = current["id"]
        tasks = [(query_id(conn, title, template), title, template)
                 for title,template in dict.fromkeys(selected)]
        saved = set(conn.scalars(text("""
            select query_id from service.performance_results where experiment_id=:id
        """), {"id":exp}))
        if not overwrite:
            tasks = [task for task in tasks if task[0] not in saved]
        if not tasks:
            raise ValueError("Для выбранных запросов замеры уже сохранены. Разрешите замену для повторного теста.")
        check_sizes(conn, current["sizes"])
        for i, (qid, title, _) in enumerate(tasks):
            if progress:
                progress(i, len(tasks), title)
            conn.execute(text("call service.run_performance_test(:exp,:qid,:reps,:overwrite)"),
                         dict(exp=exp,qid=qid,reps=repeats,overwrite=overwrite))
    return len(tasks)


def results(engine, exp):
    with engine.connect() as conn:
        df = pd.read_sql(text("""
            select q.query_name, p.original_time, p.generated_time,
                   round(p.generated_time/nullif(p.original_time,0),3) as ratio,
                   p.repetitions,p.measured_at, q.query_text
            from service.performance_results p
            join service.test_queries q on q.id=p.query_id
            where p.experiment_id=:id order by p.id
        """),conn,params={"id":exp})
    df.columns = ["Запрос","source, мс","synthetic, мс","Коэффициент","Повторов","Дата замера","SQL"]
    return df


def show_results(engine, exp):
    frame = results(engine, exp)
    st.subheader(f"Время выполнения · эксперимент №{exp}")
    if frame.empty:
        st.info("Для этого эксперимента ещё нет измерений.")
        return
    st.caption("Среднее время по каждому запросу. Коэффициент = synthetic / source. "
               "Значение 2 означает, что на синтетических данных запрос занял вдвое больше времени.")
    st.dataframe(frame.drop(columns="SQL"), hide_index=True, width="stretch",
                 column_config={c:st.column_config.NumberColumn(format="%.3f")
                                for c in ["source, мс","synthetic, мс","Коэффициент"]})
    labels = [f"{i+1}. {name}" for i,name in enumerate(frame["Запрос"])]
    if len(labels)>12:
        pick = st.selectbox("Группа на графике",range(0,len(labels),12),
                            format_func=lambda n: f"{n+1}–{min(n+12,len(labels))}",
                            key=f"graph{exp}")
    else:
        pick = 0
    data = frame.iloc[pick:pick+12].copy()
    data["Запрос"] = labels[pick:pick+12]
    values = data.melt(id_vars="Запрос", value_vars=["source, мс","synthetic, мс"],
                       var_name="Набор", value_name="Время")
    chart = alt.Chart(values).mark_bar(cornerRadiusEnd=3).encode(
        x=alt.X("Время:Q", title="Среднее время выполнения, мс"),
        y=alt.Y("Запрос:N", title=None, sort=labels[pick:pick+12], axis=alt.Axis(labelLimit=300)),
        yOffset="Набор:N",
        color=alt.Color("Набор:N", title=None, legend=alt.Legend(orient="top"),
                        scale=alt.Scale(domain=["source, мс","synthetic, мс"],
                                        range=["#24A89D","#E39435"])),
        tooltip=["Запрос:N","Набор:N",alt.Tooltip("Время:Q",format=".3f")])
    st.altair_chart(chart.properties(height=max(105,len(data)*52)),width="stretch")
    with st.expander("SQL сохранённых запросов"):
        index = st.selectbox("Запрос из истории",range(len(labels)),format_func=labels.__getitem__,
                             key=f"sql{exp}")
        st.code(frame.iloc[index]["SQL"],language="sql")


def performance_page(engine):
    try:
        with engine.connect() as conn:
            run = current_run(conn)
    except ValueError as exc:
        st.info(str(exc))
        return
    exp = run["id"]
    st.subheader(f"Эксперимент №{exp} · {run['method']}")
    st.dataframe(run["sizes"],hide_index=True,width="stretch")
    groups = run["groups"]
    group = st.radio("Набор запросов",list(groups),horizontal=True)
    queries = groups[group]
    key = f"{exp}_{group}"
    all_queries = st.checkbox("Выбрать все запросы", value=group=="Такси",key="all"+key)
    labels = [f"{i+1}. {q[0]}" for i,q in enumerate(queries)]
    if all_queries:
        indexes = list(range(len(queries)))
    else:
        indexes = st.multiselect("Какие запросы выполнить", range(len(queries)),
                                 format_func=labels.__getitem__, key="chosen"+key)
    chosen = [queries[i] for i in indexes]
    if chosen:
        with st.expander(f"Проверить SQL · выбрано запросов — {len(chosen)}"):
            n = st.selectbox("Предпросмотр",indexes,format_func=labels.__getitem__,key="preview"+key)
            for schema in ("source","synthetic"):
                st.code("explain (analyze, format json)\n"+render(queries[n][1],schema)+";",language="sql")
    repeats = st.number_input("Повторений на каждую схему",1,30,5)
    st.caption("Перед измерением обновляется статистика таблиц. Один прогрев на каждой "
               "схеме исключается из среднего. Из плана берётся только Execution Time. "
               "Время планирования и передачи результата в приложение не учитывается.")
    overwrite = st.checkbox("Заменить ранее сохранённые замеры выбранных запросов",
                            key="overwrite"+key, value=False)
    if not overwrite:
        st.caption("Запросы, уже измеренные в этом эксперименте, будут пропущены.")
    if st.button("Запустить тестирование",type="primary",key=repr(("run",run["token"],group)),
                 disabled=not chosen):
        bar = st.progress(0,text="Проверяем объёмы данных")
        def progress(i,total,title):
            bar.progress(i/total,text=f"{i+1} из {total} · {title}")
        try:
            count = run_tests(engine,run["token"],group,chosen,repeats,overwrite,progress)
        except ValueError as exc:
            st.warning(str(exc))
        except (SQLAlchemyError,psycopg.Error) as exc:
            code = getattr(getattr(exc,"orig",exc),"sqlstate",None)
            reason = {"42501":"Проверьте права на таблицы service и рабочие схемы.",
                      "55P03":"Таблицы заняты. Завершите открытые транзакции в pgAdmin.",
                      "57014":"Превышено время ожидания запроса."}
            st.error("Замеры отменены. "+reason.get(code,f"Код PostgreSQL {code or 'не получен'}."))
        else:
            st.success(f"Сохранено результатов — {count}. Повторений на схему — {repeats}.")
        finally:
            bar.empty()
    show_results(engine,exp)
