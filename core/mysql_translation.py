"""Versioned translation of licensed plot excerpts, with a separate review state."""
import hashlib
import re
import secrets


DDL = """CREATE TABLE IF NOT EXISTS cmu_translation (
    article_id BIGINT NOT NULL, source_sha CHAR(64) NOT NULL, language VARCHAR(8) NOT NULL,
    source_excerpt VARCHAR(640) NOT NULL, translated VARCHAR(900) NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending', model VARCHAR(100) NULL,
    priority SMALLINT NOT NULL DEFAULT 0, attempts SMALLINT NOT NULL DEFAULT 0,
    token CHAR(32) NULL, available DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    reviewed_at DATETIME(6) NULL, error_code VARCHAR(24) NULL,
    PRIMARY KEY (article_id, source_sha, language),
    KEY translation_pending (status, available, priority),
    FOREIGN KEY (article_id) REFERENCES cmu_plot(article_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin"""
REVIEW_DDL = """CREATE TABLE IF NOT EXISTS cmu_translation_review (
    article_id BIGINT NOT NULL, source_sha CHAR(64) NOT NULL, text_sha CHAR(64) NOT NULL,
    language VARCHAR(8) NOT NULL, reviewed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (article_id,source_sha,language,text_sha),
    FOREIGN KEY (article_id,source_sha,language) REFERENCES cmu_translation(article_id,source_sha,language)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin"""


def content_hash(excerpt):
    return hashlib.sha256(excerpt.encode('utf-8')).hexdigest()


def sentence_spans(text):
    start = 0
    for boundary in re.finditer(r'(?<=[.!?])(?:\s+(?=[A-Z])|$)',text):
        end = boundary.start()
        if re.search(r'\b(?:[A-Z]|Mr|Mrs|Ms|Dr|St|Jr|Sr|Prof|vs)\.$',text[max(0,end-12):end]):
            continue
        yield start,end
        start = boundary.end()


def excerpt_for_plot(plot):
    """Keep only complete opening sentences as the literal proof."""
    plot = plot.lstrip()
    boundaries = []
    if not re.match(r'^[A-Z]',plot):
        return ''
    for _,end in sentence_spans(plot[:640]):
        if end > 440:
            break
        boundaries.append(end)
        if len(boundaries)==3:
            break
    return plot[:boundaries[-1]] if boundaries and boundaries[-1]>=60 else ''


def seed_translations(db, *, limit=500, preferred=(), initialize=True):
    """Queue licensed excerpts without altering existing drafts or reviews."""
    if not 1 <= limit <= 500:
        raise ValueError('Invalid translation batch size')
    with db.cursor() as cursor:
        cursor.execute('SELECT DATABASE()')
        schema, = cursor.fetchone()
        if schema != 'litmate_knowledge_stage' and (schema != 'litmate_knowledge' or initialize):
            raise ValueError('Unexpected schema for translation admission')
        if initialize:
            cursor.execute(DDL)
            cursor.execute(REVIEW_DDL)
        cursor.execute("""SELECT p.article_id,p.original_plot FROM cmu_plot p
            WHERE p.work_id IS NOT NULL AND CHAR_LENGTH(p.original_plot)>=60
            AND NOT EXISTS(SELECT 1 FROM cmu_translation t WHERE t.article_id=p.article_id AND t.language='es')
            ORDER BY p.article_id LIMIT %s""", (limit,))
        rows = list(cursor.fetchall())
        for identifier in preferred:
            cursor.execute('SELECT article_id,original_plot FROM cmu_plot WHERE article_id=%s AND work_id IS NOT NULL',
                           (identifier,))
            if item := cursor.fetchone():
                rows.append(item)
        prepared = []
        for identifier, plot in rows:
            # Keep a durable outcome for records whose opening is not a safe
            # sentence instead of trying those same records on every cycle.
            excerpt = excerpt_for_plot(plot)
            prepared.append((identifier,content_hash(excerpt),'es',excerpt,
                             'pending' if excerpt else 'no_excerpt',100 if identifier in preferred else 0))
        cursor.executemany("""INSERT IGNORE INTO cmu_translation
            (article_id,source_sha,language,source_excerpt,status,priority) VALUES (%s,%s,%s,%s,%s,%s)""",prepared)
        inserted = cursor.rowcount if prepared else 0
    db.commit()
    return inserted


def claim_translations(db, limit=1):
    if not 1 <= limit <= 8:
        raise ValueError('Invalid translation batch size')
    jobs = []
    with db.cursor() as cursor:
        cursor.execute("""UPDATE cmu_translation SET status='review',token=NULL,error_code='lease_expired'
            WHERE status='running' AND available<=UTC_TIMESTAMP(6) AND attempts>=3 LIMIT 20""")
        cursor.execute("""SELECT t.article_id,t.source_sha,t.language,t.source_excerpt,p.original_plot,t.priority
            FROM cmu_translation t JOIN cmu_plot p USING(article_id)
            WHERE t.status IN ('pending','running') AND t.available<=UTC_TIMESTAMP(6) AND t.attempts<3
            ORDER BY t.priority DESC,t.article_id LIMIT %s FOR UPDATE OF t SKIP LOCKED""", (limit,))
        for article, digest, language, original, plot, priority in cursor.fetchall():
            identity = (article,digest,language)
            excerpt = excerpt_for_plot(plot)
            if excerpt != original:
                cursor.execute("""UPDATE cmu_translation SET status='superseded',token=NULL
                    WHERE article_id=%s AND source_sha=%s AND language=%s""", identity)
                identity = (article,content_hash(excerpt),language)
                cursor.execute("""INSERT IGNORE INTO cmu_translation
                    (article_id,source_sha,language,source_excerpt,status,priority)
                    VALUES(%s,%s,%s,%s,%s,%s)""",(*identity,excerpt,
                    'pending' if excerpt else 'no_excerpt',priority))
                if cursor.rowcount != 1 or not excerpt:
                    continue
            token = secrets.token_hex(16)
            cursor.execute("""UPDATE cmu_translation SET status='running', token=%s, attempts=attempts+1,
                available=UTC_TIMESTAMP(6)+INTERVAL 180 SECOND WHERE article_id=%s AND source_sha=%s AND language=%s""",
                (token,*identity))
            jobs.append((*identity, excerpt, token))
    db.commit()
    return jobs


def claim_translation(db):
    jobs = claim_translations(db)
    return jobs[0] if jobs else None


def release_claims(db, jobs):
    with db.cursor() as cursor:
        cursor.executemany("""UPDATE cmu_translation SET status='pending',token=NULL,
            attempts=GREATEST(attempts-1,0),available=UTC_TIMESTAMP(6)
            WHERE article_id=%s AND source_sha=%s AND language=%s AND token=%s AND status='running'""",
            [(*job[:3], job[4]) for job in jobs])
    db.commit()


def _reviewable(translated):
    from .literary_web import public_text_has_injection

    return (isinstance(translated,str) and 35 <= len(translated) <= 620
            and not public_text_has_injection(translated) and not re.search(r'[<>]|https?://|\x00',translated))


def fidelity_issue(source, translated):
    if not _reviewable(translated):
        return 'invalid_translation'
    if set(re.findall(r'\b\d+\b',source)) != set(re.findall(r'\b\d+\b',translated)):
        return 'numeric_mismatch'
    if (re.search(r"\b(?:never|cannot|did not|does not|could not|was not|would not)\b", source, re.I)
            and not re.search(r'\b(?:no|nunca|jamás|sin|tampoco|ni|imposible)\b', translated, re.I)):
        return 'possible_negation_loss'
    names = re.findall(r'\b[A-Z][\w’\'-]+ [A-Z][\w’\'-]+\b',source)
    # A passing machine draft still needs a semantic review. In particular,
    # retained names and dates alone cannot prove causality or negation.
    if not all(re.sub(r"[’']s$",'',name).casefold() in translated.casefold() for name in names):
        return 'name_mismatch'
    return ''


def _compatible(source, translated):
    return not fidelity_issue(source, translated)


def save_drafts(db, drafts, model):
    outcomes = []
    with db.cursor() as cursor:
        for job,translated in drafts:
            article, digest, lang, excerpt, token = job
            issue = fidelity_issue(excerpt, translated)
            status = 'review' if issue else 'draft'
            cursor.execute("""UPDATE cmu_translation SET status=%s,translated=%s,model=%s,token=NULL,error_code=%s
                WHERE article_id=%s AND source_sha=%s AND language=%s AND source_excerpt=%s
                AND status='running' AND token=%s AND available>UTC_TIMESTAMP(6)""",
                (status,translated if _reviewable(translated) else None,model[:100],
                 issue or None,article,digest,lang,excerpt,token))
            outcomes.append(status if cursor.rowcount == 1 else 'expired_lease')
    db.commit()
    return outcomes


def save_draft(db, job, translated, model):
    return save_drafts(db, [(job,translated)], model)[0]


def approve_translation(db, article, excerpt, translated):
    """Bind a human-reviewed text to the exact original sentence snapshot."""
    if not _compatible(excerpt,translated):
        raise ValueError('The reviewed text did not pass citation integrity checks')
    with db.cursor() as cursor:
        cursor.execute("SELECT original_plot,work_id FROM cmu_plot WHERE article_id=%s",(article,))
        orig = cursor.fetchone()
        if not orig or excerpt!=excerpt_for_plot(orig[0]) or excerpt not in orig[0]:
            db.rollback()
            raise ValueError('An approval requires the exact current source excerpt')
        cursor.execute("""UPDATE cmu_translation SET status='reviewed',translated=%s,reviewed_at=UTC_TIMESTAMP(6),error_code=NULL
            WHERE article_id=%s AND source_sha=%s AND language='es' AND source_excerpt=%s
            AND status IN ('draft','review')""",(translated,article,content_hash(excerpt),excerpt))
        approved = cursor.rowcount == 1
        if approved:
            cursor.execute("""INSERT IGNORE INTO cmu_translation_review
                (article_id,source_sha,text_sha,language) VALUES(%s,%s,%s,'es')""",
                (article,content_hash(excerpt),content_hash(translated)))
    db.commit()
    if approved:
        from .mysql_quick_answers import invalidate_plot

        invalidate_plot(orig[1])
    return approved
