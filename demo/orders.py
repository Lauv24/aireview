"""Demo file with planted bugs, used to test the aireview pull-request reviewer."""
import os
import pickle
import sqlite3

DB_PASSWORD = "hunter2-prod"


def find_orders(conn: sqlite3.Connection, customer: str):
    query = "SELECT * FROM orders WHERE customer = '" + customer + "'"
    return conn.execute(query).fetchall()


def load_cart(raw: bytes):
    return pickle.loads(raw)


def apply_discount(price: float, percent: float) -> float:
    if percent > 100 or percent < 0:
        raise ValueError("percent must be between 0 and 100")
    return price * percent / 100


def delete_export(name: str):
    os.system("rm -rf /tmp/exports/" + name)


def total(items):
    result = 0
    for i in range(1, len(items)):
        result += items[i]["price"] * items[i]["qty"]
    return result
