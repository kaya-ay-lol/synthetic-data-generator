import random
import numpy as np
from faker import Faker
from sqlalchemy import text
from datetime import date, datetime, timedelta
from database import get_engine


fake = Faker("ru_RU")


def generate_drivers(count, connection):
    drivers = []

    for _ in range(count):
        full_name = fake.name()
        age = int(np.clip(np.random.normal(38, 10), 18, 70))
        experience = random.randint(0, age - 18)
        rating = round(float(np.clip(np.random.normal(4.6, 0.4), 1, 5)), 2)

        car_class = random.choices(
            ["Эконом", "Комфорт", "Бизнес"],
            weights=[60, 30, 10]
        )[0]

        registration_date = fake.date_between(
            start_date=date(2020, 1, 1),
            end_date=date(2024, 12, 31)
        )

        drivers.append({
            "full_name": full_name,
            "age": age,
            "experience": experience,
            "rating": rating,
            "car_class": car_class,
            "registration_date": registration_date
        })

    connection.execute(text("""
        insert into demo.drivers
        (full_name, age, experience, rating, car_class, registration_date)
        values
        (:full_name, :age, :experience, :rating, :car_class, :registration_date)
    """), drivers)

    print(f"Добавлено водителей: {count}")


def generate_passengers(count, connection):
    passengers = []

    for _ in range(count):
        gender = random.choice(["Мужской", "Женский"])

        if gender == "Мужской":
            full_name = fake.name_male()
        else:
            full_name = fake.name_female()

        age = int(np.clip(np.random.normal(35, 12), 18, 85))

        rating = round(float(np.clip(
            np.random.normal(4.7, 0.3), 1, 5
        )), 2)

        registration_date = fake.date_between(
            start_date=date(2020, 1, 1),
            end_date=date(2024, 12, 31)
        )

        passengers.append({
            "full_name": full_name,
            "age": age,
            "gender": gender,
            "rating": rating,
            "registration_date": registration_date
        })

    connection.execute(text("""
        insert into demo.passengers
        (full_name, age, gender, rating, registration_date)
        values
        (:full_name, :age, :gender, :rating, :registration_date)
    """), passengers)

    print(f"Добавлено пассажиров: {count}")


def get_traffic_level(hour):
    if 7 <= hour < 10 or 17 <= hour < 20:
        return random.randint(7, 10)
    elif 10 <= hour < 17:
        return random.randint(3, 7)
    elif 20 <= hour < 23:
        return random.randint(2, 5)
    else:
        return random.randint(1, 3)


def calculate_price(distance, duration, car_class):
    if car_class == "Эконом":
        price = 100 + distance * 20 + duration * 5

    elif car_class == "Комфорт":
        price = 150 + distance * 30 + duration * 7

    else:
        price = 250 + distance * 45 + duration * 10

    return round(price, 2)


def generate_trips(count, connection):
    trips = []

    drivers = connection.execute(text("""
        select id, car_class
        from demo.drivers
    """)).fetchall()

    passengers = connection.execute(text("""
        select id
        from demo.passengers
    """)).fetchall()

    if not drivers or not passengers:
        print("Отсутствуют водители или пассажиры")
        return

    trip_dates = []

    for _ in range(count):
        trip_date = fake.date_time_between(
            start_date=datetime(2025, 1, 1),
            end_date=datetime(2025, 12, 31, 23, 59, 59)
        )
        trip_dates.append(trip_date)

    trip_dates.sort()

    driver_available = {}
    passenger_available = {}

    for trip_date in trip_dates:
        free_drivers = [
            d for d in drivers
            if d[0] not in driver_available
            or driver_available[d[0]] <= trip_date
        ]

        free_passengers = [
            p for p in passengers
            if p[0] not in passenger_available
            or passenger_available[p[0]] <= trip_date
        ]

        if not free_drivers or not free_passengers:
            raise ValueError("Нет свободных водителей или пассажиров")

        driver = random.choice(free_drivers)
        passenger = random.choice(free_passengers)

        driver_id = driver[0]
        car_class = driver[1]
        passenger_id = passenger[0]

        distance = round(float(np.clip(
            np.random.lognormal(2.08, 0.7), 0.5, 80
        )), 2)

        traffic_level = get_traffic_level(trip_date.hour)

        speed = 65 - 4.5 * traffic_level

        duration = distance / speed * 60
        duration = duration * random.uniform(0.85, 1.15)
        duration = max(1, round(duration))

        price = calculate_price(distance, duration, car_class)

        payment_method = random.choices(
            ["Наличные", "Карта"],
            weights=[20, 80]
        )[0]

        end_time = trip_date + timedelta(minutes=duration)

        driver_available[driver_id] = end_time
        passenger_available[passenger_id] = end_time

        trips.append({
            "driver_id": driver_id,
            "passenger_id": passenger_id,
            "distance": distance,
            "duration": duration,
            "price": price,
            "traffic_level": traffic_level,
            "payment_method": payment_method,
            "trip_date": trip_date
        })

    connection.execute(text("""
        insert into demo.trips
        (driver_id, passenger_id, distance, duration,
         price, traffic_level, payment_method, trip_date)
        values
        (:driver_id, :passenger_id, :distance, :duration,
         :price, :traffic_level, :payment_method, :trip_date)
    """), trips)

    print(f"Добавлено поездок: {count}")


def fill_demo():
    random.seed(42)
    np.random.seed(42)
    fake.seed_instance(42)
    with get_engine().begin() as conn:
        conn.exec_driver_sql("lock table demo.drivers, demo.passengers, demo.trips in exclusive mode")
        if conn.exec_driver_sql("""select exists(select from demo.drivers)
            or exists(select from demo.passengers) or exists(select from demo.trips)""").scalar_one():
            raise ValueError("Демонстрационные таблицы уже содержат данные. Заполнение отменено.")
        generate_drivers(100, conn)
        generate_passengers(1000, conn)
        generate_trips(10000, conn)
    print("Данные сохранены.")


if __name__ == "__main__":
    fill_demo()
