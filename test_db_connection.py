from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
import os
import sys

db_url = os.getenv("DATABASE_URL")
if not db_url:
    print("DATABASE_URL is not set")
    sys.exit(1)

print("Attempting to connect to the database in DATABASE_URL")

try:
    engine = create_engine(db_url)
    connection = engine.connect()
    print("Successfully connected to the database!")
    
    # Optional: Run a simple query
    result = connection.execute("SELECT 1").fetchone()
    print(f"Query result: {result}")
    
    connection.close()
except Exception as e:
    print(f"Failed to connect: {type(e).__name__}")
    sys.exit(1)
