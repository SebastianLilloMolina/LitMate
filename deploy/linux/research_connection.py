"""Minimum-privilege MySQL identities for bibliographic operations."""
from pathlib import Path
from contextlib import contextmanager


HOST = 'host.docker.internal'
SCHEMA = 'litmate_knowledge'
CA = '/app/data/tls/mysql-ca.pem'
IDENTITIES = {
    'reader': 'litmate_research_reader',
    'operator': 'litmate_research_operator',
    'worker': 'litmate_research_worker',
    'translator': 'litmate_research_translator',
}


def params(role):
    return {
        'host': HOST, 'port': 3306, 'database': SCHEMA, 'user': IDENTITIES[role],
        'password': Path(f'/run/litmate-research/{role}/password').read_text(encoding='ascii').strip(),
        'charset': 'utf8mb4', 'connect_timeout': 3, 'read_timeout': 8, 'write_timeout': 8,
        'ssl_ca': CA, 'ssl_verify_cert': True, 'ssl_verify_identity': True,
    }


def django_config(role, *, schema=SCHEMA):
    options = params(role)
    options.pop('database')
    return dict(ENGINE='django.db.backends.mysql', NAME=schema,
                HOST=options.pop('host'), PORT=options.pop('port'), USER=options.pop('user'),
                PASSWORD=options.pop('password'), OPTIONS=options, CONN_MAX_AGE=0)


@contextmanager
def open_mysql(role):
    """A fresh verified connection for one unit of work, never shared across threads."""
    import pymysql

    db = pymysql.connect(**params(role))
    try:
        yield db
    finally:
        if db.open:
            db.close()
