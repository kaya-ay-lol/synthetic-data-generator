import streamlit as st
from sqlalchemy.exc import SQLAlchemyError
from database import get_engine, connect_source, schemas, tables, preview, import_tables
from comparison import comparison_page
from performance import performance_page
from analysis import workspace
from generation import generation_page, history_page


st.set_page_config(page_title="Генератор данных", page_icon="📊", layout="wide")
st.sidebar.title("Генератор данных")
page = st.sidebar.radio("Навигация", ["Импорт данных", "Просмотр данных", "Статистический анализ",
    "Генерация данных", "Тестирование БД", "История экспериментов", "Сравнение экспериментов"])
st.sidebar.divider()
st.sidebar.caption("PostgreSQL · synthetic_data_db")
st.title(page)
st.caption({"Сравнение экспериментов":"Сохранённые результаты · service", "Тестирование БД":"source и synthetic · EXPLAIN ANALYZE", "Генерация данных":"source → synthetic", "История экспериментов":"Схема · service"}.get(page, "Рабочая схема · source"))
state = st.session_state


def show_error(error):
    if isinstance(error, ValueError):
        st.error(str(error))
        return
    code = getattr(getattr(error, "orig", None), "sqlstate", None)
    hints = {"42883": "Нет нужной функции или процедуры. Выполните update.sql из этой версии проекта.",
             "42703": "Проверьте столбцы таблиц и выполните update.sql в рабочей базе.",
             "42501": "Недостаточно прав для чтения или создания таблиц.",
             "2BP01": "Другие объекты зависят от таблиц source. Замена отменена.",
             "55P03": "Таблица занята. Закройте открытые транзакции и повторите.",
             "23503": "Не удалось восстановить связи. Проверьте доступ к строкам источника."}
    st.error(hints.get(code, "Проверьте адрес сервера, базу, пароль, права и параметры подключения."))
    if code:
        st.caption(f"Код PostgreSQL {code}")


def select_source():
    mode = st.radio("Источник данных", ["Пример такси", "Другая база PostgreSQL"],
                    horizontal=True)
    if mode == "Пример такси":
        st.write("Таблицы из локальной схемы demo.")
        if st.button("Открыть demo", type="primary"):
            state.local = True
            st.rerun()
        return
    with st.form("connect", clear_on_submit=False):
        left, right = st.columns([3, 1])
        host = left.text_input("Сервер", "localhost")
        port = right.number_input("Порт", 1, 65535, 5432)
        database = st.text_input("База данных")
        user = st.text_input("Пользователь")
        password = st.text_input("Пароль", type="password")
        tls = st.checkbox("Проверять сертификат сервера (SSL verify-full)", value=True)
        st.caption("Для локального сервера без сертификата снимите флажок. "
                   "Используйте учётную запись с доступом на чтение.")
        if st.form_submit_button("Подключиться", type="primary"):
            if not all([host.strip(), database.strip(), user.strip()]):
                raise ValueError("Заполните сервер, базу и пользователя.")
            remote = connect_source(host.strip(), int(port), database.strip(),
                                    user.strip(), password, tls)
            schemas(remote)
            state.remote = remote
            state.local = False
            st.rerun()


def choose_tables():
    local = state.local
    source = state.target if local else state.remote
    label = "Локальный пример такси" if local else source.url.database
    st.subheader(label)
    if st.button("Сменить источник"):
        if not local:
            state.pop("remote").dispose()
        state.pop("local")
        st.rerun()

    options = ["demo"] if local else [s for s in schemas(source) if s != "source" or source.url.database != state.target.url.database]
    if not options:
        st.info("Нет доступных схем. Имя source зарезервировано.")
        return
    schema = st.selectbox("Схема", options,
                          index=options.index("public") if "public" in options else 0)
    names = tables(source, schema)
    if not names:
        st.info("В этой схеме нет таблиц. Выберите другую схему.")
        return

    everything = st.checkbox("Выбрать все таблицы")
    selected = names if everything else st.multiselect("Таблицы для импорта", names,
                                                        key="table_" + schema)
    if not selected:
        return
    approved = preview(source, schema, selected)
    extra = sorted(set(approved) - set(selected))
    if extra:
        st.info("Для сохранения связей будут также загружены " + ", ".join(extra))
    st.write("Итоговый набор")
    st.code(", ".join(approved), language=None)
    st.caption("Копируются строки, типы, обязательность полей, первичные и внешние ключи "
               "и обычные ограничения уникальности. Это снимок данных без автоматической "
               "нумерации, триггеров и значений по умолчанию.")
    if not local:
        st.caption("Пользовательские CHECK из внешней базы не переносятся.")
    old = tables(state.target, "source")
    confirmed = False
    if old:
        st.warning("Будут заменены ВСЕ текущие таблицы схемы source, в том числе "
                   "не вошедшие в новый набор. Схемы demo, service и synthetic сохранятся.")
        st.code(", ".join(old), language=None)
        confirmed = st.checkbox("Подтверждаю замену перечисленных таблиц",
                                key="confirm" + repr((schema, old, approved)))
    if st.button("Импортировать в source", type="primary", disabled=bool(old and not confirmed)):
        with st.spinner("Переносим данные и проверяем связи…"):
            results = import_tables(source, state.target, schema, selected, approved, old, confirmed)
        state.pop("generation_report", None)
        state.report = results
        state.pop("local")
        if not local:
            state.pop("remote").dispose()
        st.rerun()


def main():
    if "target" not in state:
        state.target = get_engine()
    if page == "Сравнение экспериментов":
        comparison_page(state.target)
        return
    if page == "Тестирование БД":
        performance_page(state.target)
        return
    if page == "Генерация данных":
        generation_page(state.target)
        return
    if page == "История экспериментов":
        history_page(state.target)
        return
    if page != "Импорт данных":
        workspace(state.target, page == "Статистический анализ")
        return
    if "report" in state:
        results = state.report
        count = sum(row["В source"] for row in results)
        st.success(f"Импорт завершён. Таблиц — {len(results)}, строк — {count}.")
        st.table(results)
        st.caption("История экспериментов сохранена. Синтетические данные предыдущего "
                   "запуска не обновлялись.")
        if st.button("Новый импорт"):
            state.pop("report")
            st.rerun()
    elif "local" in state:
        choose_tables()
    else:
        select_source()


try:
    main()
except (ValueError, SQLAlchemyError) as error:
    show_error(error)
    if page == "Импорт данных":
        st.caption("Импорт не завершён. Незавершённые изменения отменены.")
