"""Import catalogue evidence from the official Gutenberg CSV into LitMate MySQL.

Snapshots and the draft manifest are kept outside the application. The import
only inserts new bibliographic rows and runs in transactions of 100 items.
"""
import argparse
import csv
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

import pymysql

from core.literary_gutenberg import CATALOG_URL, catalog_record
from core.literary_identity import normalize_identity, stable_work_id
from core.literary_web import public_text_has_injection


def identity(title, author):
    return normalize_identity(title), tuple(sorted(normalize_identity(author).split()))


def query(db, sql, args=()):
    with db.cursor() as cursor:
        cursor.execute(sql, args or None)
        return cursor.fetchall()


def read_catalogue(db):
    works = {key: (title, author) for key, title, author in query(
        db, "SELECT id,title,author FROM research_work")}
    for key, title, author in query(db, "SELECT work_id,title,author FROM bibliographic_work"):
        works.setdefault(key, (title, author))
    identities = defaultdict(set)
    for key, (title, author) in works.items():
        identities[identity(title, author)].add(key)
    for title, author, key in query(db, "SELECT title_key,author_key,work_id FROM mem_memory_aliases"):
        if key in works:
            identities[identity(title, author)].add(key)
    urls = {url: key for key,url in query(db, """SELECT id,JSON_UNQUOTE(JSON_EXTRACT(record,'$.url'))
        FROM research_evidence WHERE requirement='metadata' AND
        JSON_UNQUOTE(JSON_EXTRACT(record,'$.provider'))='gutenberg'""")}
    return works, identities, urls


def prepare(db, path):
    works, identities, urls = read_catalogue(db)
    counts, entries = Counter(), []
    known_links = set(urls)
    editions = defaultdict(list)
    with path.open("rb") as src:
        checksum = hashlib.file_digest(src, "sha256").hexdigest()
    with gzip.open(path, "rt", newline="", encoding="utf-8-sig") as src:
        for raw in csv.DictReader(src):
            counts["scanned"] += 1
            record = catalog_record(raw)
            if not record or not ({"en", "es"} & set(record["languages"])):
                continue
            source = record["book"]
            if public_text_has_injection(" ".join([source["title"], source["author"], *source["categories"]])):
                counts["unsafe_or_invalid"] += 1
                continue
            if not source["categories"]:
                continue
            pair = identity(source["title"],source["author"])
            if all(pair) and not (len(pair[1]) == 1 and pair[1][0] in {"unknown", "anonymous", "various", "anonimo"}):
                editions[pair].append((source, raw["Issued"]))
    for pair, group in editions.items():
        matched = identities.get(pair, set())
        if len(matched) > 1:
            counts["ambiguous_editions"] += len(group)
            continue
        if not matched:
            group = [(source, release) for source, release in group if source["language"] == "es"]
            if not group:
                continue
            first = group[0][0]
            identifier = stable_work_id(first["title"], first["author"])
            title, author = first["title"], first["author"]
        else:
            identifier, = matched
            title, author = works[identifier]
        for source, release in group:
            url = source["url"]
            if url in known_links:
                counts["already_linked"] += 1
                continue
            known_links.add(url)
            evidence = {
                **source, "provider": "gutenberg", "policy": source["storage_policy"],
                "work_id": identifier, "work_title": title, "work_author": author,
                "work_binding_verified": True,
                "description": f'{source["title"]}, de {source["author"]}.\n'
                               f'Materias de catálogo: {", ".join(source["categories"])}.',
                "provenance": {"dataset_url": CATALOG_URL, "sha256": checksum,
                               "ebook_release_date": release, "scope": "edition_metadata"},
            }
            counts["matched_editions" if matched else "new_spanish_editions"] += 1
            entries.append((identifier, title, author, not bool(matched), evidence))
    counts["affected_works"] = len({row[0] for row in entries})
    counts["new_works"] = len({row[0] for row in entries if row[3]})
    return counts, entries


def apply(db, entries):
    written = Counter()
    for offset in range(0, len(entries), 100):
        batch = entries[offset:offset + 100]
        with db.cursor() as cursor:
            cursor.execute("SET SESSION innodb_lock_wait_timeout=3")
            additions = [(key, title, author, normalize_identity(title), normalize_identity(author))
                         for key,title,author,new,_ in batch if new]
            if additions:
                cursor.executemany(
                    "INSERT IGNORE INTO bibliographic_work (work_id,title,author,title_key,author_key) "
                    "VALUES (%s,%s,%s,%s,%s)", additions)
                written["bibliographic_work"] += cursor.rowcount
            cursor.executemany("INSERT IGNORE INTO research_work (id,title,author) VALUES (%s,%s,%s)",
                               [(key,title,author) for key,title,author,_,_ in batch])
            written["research_work"] += cursor.rowcount
            evidence = []
            for key, title, author, _, record in batch:
                payload = json.dumps(record,sort_keys=True,ensure_ascii=False)
                evidence.append((key,"metadata",hashlib.sha256(payload.encode()).hexdigest(),payload))
            cursor.executemany(
                "INSERT IGNORE INTO research_evidence (id,requirement,digest,record) VALUES (%s,%s,%s,%s)", evidence)
            written["evidence"] += cursor.rowcount
        db.commit()
    return written


def connection(schema):
    from reader_accounts.signing_key import _dpapi

    project = Path(r"G:\Proyecto\Litmate")
    ca = Path(r"G:\Proyecto\LitMate-Deploy\data\tls\mysql-ca.pem")
    secret = _dpapi((project / "data/production/mysql.dpapi").read_bytes(), decrypt=True).decode()
    return pymysql.connect(host="127.0.0.1",user="root",password=secret,ssl_ca=str(ca),
                           ssl_verify_cert=True,database=schema,charset="utf8mb4",autocommit=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv",type=Path)
    parser.add_argument("--report",type=Path,required=True)
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--restore",type=Path)
    args = parser.parse_args()
    if args.apply:
        if not args.restore:
            parser.error("--apply requiere indicar el respaldo verificado")
        records = json.loads((args.restore / "sha256.json").read_text(encoding="utf-8"))
        assert records["litmate_knowledge"]["restore_verified"] and records["litmate_memory"]["restore_verified"]
    with connection("litmate_knowledge") as db:
        counts, rows = prepare(db,args.csv)
        db.rollback()
        report = {"dataset":CATALOG_URL,"proposed":counts, "applied":args.apply}
        with args.report.open("x",encoding="utf-8") as stream:
            json.dump({"plan":report,"rows":rows},stream,ensure_ascii=False)
        if args.apply:
            report["written"] = apply(db,rows)
    print(json.dumps(report,ensure_ascii=False))


if __name__ == "__main__":
    main()

