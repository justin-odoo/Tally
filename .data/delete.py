import sqlite3

# Path to your SQLite database file
db_path = "state.db"

# Connect to the SQLite database
connection = sqlite3.connect(db_path)
cursor = connection.cursor()

try:
    # Delete rows where entity_type is 'product'
    cursor.execute("DELETE FROM mapping")

    # Commit changes
    connection.commit()
    print(f"{cursor.rowcount} record(s) deleted successfully.")

except sqlite3.Error as e:
    print(f"An error occurred: {e}")

finally:
    cursor.close()
    connection.close()
