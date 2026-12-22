import numpy as np
import pandas as pd
from faker import Faker
from scipy.stats import norm
from sqlalchemy import Integer, Numeric, Float, String, Boolean, Date, DateTime, Time


INDEPENDENT = "Независимая генерация"
COPULA = "Гауссова копула"
NUMBER, CATEGORY, NAME, LABEL, DATE = "Число", "Категория", "ФИО", "Новый текст", "Дата / время"


def modes(column):
    dtype = column.type
    if isinstance(dtype, (Integer, Float, Numeric)):
        return [NUMBER, CATEGORY]
    if isinstance(dtype, Boolean):
        return [CATEGORY]
    if isinstance(dtype, (Date, DateTime, Time)):
        return [DATE]
    if isinstance(dtype, String):
        if column.name.lower() in ("full_name", "fio", "фио", "fullname"):
            return [NAME, LABEL, CATEGORY]
        return [CATEGORY, LABEL, NAME]
    return []


def fit_copula(data, names):
    scores = {}
    for name in names:
        series = data[name]
        valid = series.notna().to_numpy()
        x = series[valid].to_numpy(dtype=object)
        unique, inverse, counts = np.unique(x, return_inverse=True, return_counts=True)
        if len(unique) < 2:
            continue
        z = np.full(len(series), np.nan)
        ranks = (counts.cumsum() - (counts - 1) / 2)[inverse]
        z[valid] = norm.ppf(ranks / (len(x) + 1))
        scores[name] = z
    if not scores:
        return [], None

    corr = pd.DataFrame(scores).corr().fillna(0).to_numpy()
    values, vectors = np.linalg.eigh(corr)
    factor = vectors * np.sqrt(np.maximum(values, 0))
    factor /= np.linalg.norm(factor, axis=1, keepdims=True)
    return list(scores), factor


def generate_independent(names, count, rng):
    return {name: rng.random(count) for name in names}


def generate_copula(model, count, rng):
    names, factor = model
    if not names:
        return {}
    normal = rng.standard_normal((count, len(names))) @ factor.T
    probabilities = norm.cdf(normal)
    return {name: probabilities[:, i] for i, name in enumerate(names)}


def generate_text(mode, ids, fake, genders, length):
    output = []
    for i, key in enumerate(ids):
        if mode == LABEL:
            value = f"item_{key}"
        elif genders[i] == "Мужской":
            value = fake.name_male()
        elif genders[i] == "Женский":
            value = fake.name_female()
        else:
            value = fake.name()
        if length and len(value) > length:
            raise ValueError(f"Текст не помещается в поле длиной {length}. Измените способ генерации.")
        output.append(value)
    return output


def generate_keys(parent_ids, count, rng):
    if not len(parent_ids):
        raise ValueError("У связанной таблицы нет ключей.")
    return rng.choice(parent_ids, count).tolist()


class TableGenerator:
    def __init__(self, table, data, settings, parents, method, seed):
        self.table = table
        self.settings = settings
        self.parents = parents
        self.method = method
        self.rng = np.random.default_rng(seed)
        self.fake = Faker("ru_RU")
        self.fake.seed_instance(seed)
        self.numeric = [n for n in table.c.keys() if settings.get(n) == NUMBER]
        self.model = fit_copula(data, self.numeric) if method == COPULA else None
        self.values = {}
        self.missing = {}
        for col in table.columns:
            name = col.name
            series = data[name]
            self.missing[name] = series.isna().mean()
            valid = series.dropna()
            if name in self.numeric:
                values = valid.to_numpy(dtype=object)
                if not np.isfinite(valid.to_numpy(dtype=float)).all():
                    raise ValueError(f"Проверьте диапазон {name} или выберите категорию.")
                self.values[name] = np.sort(values)
            else:
                self.values[name] = valid.to_numpy(dtype=object)

    def batch(self, start, count):
        rng = self.rng
        ids = range(start, start + count)
        if self.method == COPULA:
            probabilities = generate_copula(self.model, count, rng)
        else:
            probabilities = generate_independent(self.numeric, count, rng)

        generated = {}
        names = sorted(self.table.c.keys(), key=lambda n: self.settings.get(n) in (NAME, LABEL))
        for name in names:
            col = self.table.c[name]
            mode = self.settings.get(name)
            values = self.values[name]
            if col.primary_key:
                generated[name] = list(ids)
                continue
            if not len(values):
                generated[name] = [None] * count
                continue
            if name in self.parents:
                result = generate_keys(self.parents[name], count, rng)
            elif mode == NUMBER:
                if name in probabilities:
                    idx = (probabilities[name] * len(values)).astype(int)
                    sample = values[np.minimum(idx, len(values) - 1)]
                else:
                    sample = np.full(count, values[0], dtype=object)
                if isinstance(col.type, Integer):
                    sample = sample.astype(np.int64)
                result = sample.tolist()
            elif mode in (DATE, CATEGORY):
                result = rng.choice(values, size=count).tolist()
            else:
                result = generate_text(mode, ids, self.fake, generated.get("gender", [None]*count),
                                       getattr(col.type, "length", None))
            if self.missing[name]:
                for i in np.flatnonzero(rng.random(count) < self.missing[name]):
                    result[i] = None
            generated[name] = result
        return zip(*(generated[n] for n in self.table.c.keys()))
