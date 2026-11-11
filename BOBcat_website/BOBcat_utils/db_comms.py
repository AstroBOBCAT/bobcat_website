import os
import psycopg2  # used to connect to the database in python
from pathlib import Path

# Resolved from this file's location so the script works from any working
# directory. .db_info lives at the repository root, two levels up from
# BOBcat_website/BOBcat_utils/.
DB_INFO_PATH = Path(__file__).resolve().parents[2] / ".db_info"

# This module runs outside the docker compose, so .db_info supplies credentials
# only. Its POSTGRES_HOST/POSTGRES_PORT are in-network values ("db", 5432) that
# never resolve from the host, so the location is set here instead. 5433 is
# where docker-compose.override.yml publishes the container's 5432, kept off
# 5432 so it does not collide with a PostgreSQL installed on the machine.
DB_HOST = os.environ.get("BOBCAT_DB_HOST", "localhost")
DB_PORT = os.environ.get("BOBCAT_DB_PORT", "5433")


def get_db_info(filepath = DB_INFO_PATH):
    env_vars = {}
    if os.path.isfile(filepath):
        with open(filepath, "r") as f:
            for line in f:
                # Strip whitespace and ignore empty lines or comments
                line = line.strip()
                if not line or line.startswith("#"):
                    continue

                # Split by the first '=' character
                if "=" in line:
                    key, value = line.split("=", 1)

                    # Clean up keys and values (remove extra whitespace or quotes)
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")

                    env_vars[key] = value
        return env_vars
    else:
        print(f"Could not find {filepath} \n Try using the absolute path.")
        return None


def db_connect():
    print("in db_connect")
    db_info = get_db_info(DB_INFO_PATH)
    # This is defining where the file that holds the database connection information lives.
    # This is here to make it easy to change, however, this code may change soon to be housed
    # somewhere where the changes would only need to happen once for changing the database
    # information for all ingestion utility functions.
    # db_file = "ingest_utils/ingest_trial_db_info.txt"

    # Connect to the database in python. Credentials come from .db_info; the
    # host/port are the published ones above, not the in-network pair.
    conn = psycopg2.connect(database=db_info['POSTGRES_DB'], user=db_info['POSTGRES_USER'], password=db_info['POSTGRES_PASSWORD'],
                            host=DB_HOST, port=DB_PORT)

    print("I ran the psycopg2 conn command")
    # Create a cursor instance within the database that allows you to enter SQL commands through python.
    cur = conn.cursor()

    print("at the end of db_connect")

    return cur, conn
