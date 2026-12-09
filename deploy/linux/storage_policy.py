"""Keep offline migration tools separate from the MySQL-only runtime."""
import sys


def forbid_sqlite():
    def audit(event, args):
        if event == 'sqlite3.connect':
            raise RuntimeError('SQLite is disabled in the LitMate runtime.')

    sys.addaudithook(audit)
