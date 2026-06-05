"""
init_db.py — Run once (or on deploy) to create / migrate the database.
Usage:  python init_db.py
"""
from app import init_db

if __name__ == "__main__":
    init_db()
    print("Database ready.")
