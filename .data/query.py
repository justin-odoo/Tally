import sqlite3

# Path to your SQLite database file
db_path = "state.db"

# Connect to the SQLite database
connection = sqlite3.connect(db_path)

# Create a cursor object to interact with the database
cursor = connection.cursor()

# SQL query to fetch all records from the mapping table
select_query = "SELECT * FROM mapping"

try:
    # Execute the select query
    cursor.execute(select_query)

    # Fetch all rows from the result
    rows = cursor.fetchall()

    # Fetch column names
    column_names = [description[0] for description in cursor.description]

    # Print column names and rows
    print("Column Names:", column_names)
    for row in rows:
        print(dict(zip(column_names, row)))

except sqlite3.Error as e:
    print(f"An error occurred: {e}")

finally:
    # Close the cursor and connection
    cursor.close()
    connection.close()