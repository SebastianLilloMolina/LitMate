"""Translate only public bibliography, using a scoped writer and verified TLS."""
import argparse
import json
import sys

from core.mysql_translation import claim_translation, claim_translations, release_claims, save_draft, save_drafts, seed_translations
from .research_connection import open_mysql
from .storage_policy import forbid_sqlite


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['claim', 'save', 'claim-batch', 'save-batch', 'release-batch', 'seed'])
    args = parser.parse_args()
    forbid_sqlite()
    with open_mysql('translator') as db:
        if args.action == 'claim':
            result = claim_translation(db)
        elif args.action == 'seed':
            result = seed_translations(db,initialize=False)
        elif args.action == 'claim-batch':
            result = claim_translations(db, 6)
        elif args.action == 'release-batch':
            release_claims(db, json.load(sys.stdin))
            result = None
        elif args.action == 'save-batch':
            data = json.load(sys.stdin)
            if not 1 <= len(data['drafts']) <= 6:
                raise ValueError('Invalid translation batch')
            result = save_drafts(db, data['drafts'], data['model'])
        else:
            data = json.load(sys.stdin)
            result = save_draft(db, data['job'], data['text'], data['model'])
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
