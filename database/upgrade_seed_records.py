"""Add the seed bank and laboratory tables to an existing 13-table database."""
from database.schema_docs import table_statements
from database.validate_schema import validate
from models.db import connection

NEW_TABLES = {"Seed_Bank", "Seed_Quality_Test"}

def upgrade():
    statements = {table: sql for table, _, sql in table_statements()}
    original = {table.lower() for table in statements if table not in NEW_TABLES}
    supported = {table.lower() for table in statements}
    with connection() as db, db.cursor() as cursor:
        cursor.execute("SELECT GET_LOCK(CONCAT(LEFT(DATABASE(), 42), ':seed_records'), 15)")
        if cursor.fetchone()[0] != 1:
            raise SystemExit("Another seed records upgrade is running. Try again later.")
        cursor.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
        existing = {table.lower() for table, _ in cursor.fetchall()}
        if not original <= existing <= supported:
            raise SystemExit("Use this upgrade on a KrishiParampara database. Use database.install for a fresh database.")

        if "seed_bank" not in existing:
            cursor.execute(statements["Seed_Bank"])
        cursor.execute("SHOW COLUMNS FROM Seed_Storage WHERE Field = 'seed_bank_id'")
        if cursor.fetchone() is None:
            cursor.execute("""ALTER TABLE Seed_Storage ADD COLUMN seed_bank_id INT AFTER seed_variety_id,
                              ADD FOREIGN KEY (seed_bank_id) REFERENCES Seed_Bank(id)""")
        if "seed_quality_test" not in existing:
            cursor.execute(statements["Seed_Quality_Test"])
        validate()

if __name__ == "__main__":
    upgrade()
    print("Seed records schema is ready (15 tables).")
