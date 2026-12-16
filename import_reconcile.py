"""Reconcile every signed Talent Agent handoff candidate with active internal talent.

Every item has an explicit outcome: created, updated or review.
A historical soft-deleted record must never absorb a new candidate.
"""
import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone

from identity_quality import norm, profile_ids, url_key


def prepare(db):
    existing={r["name"] for r in db.execute("PRAGMA table_info(talent)")}
    for col,kind in (
        ("deleted_at","TEXT"),
        ("edited_fields_json","TEXT NOT NULL DEFAULT '[]'"),
        ("email","TEXT NOT NULL DEFAULT ''"),
        ("email_source","TEXT NOT NULL DEFAULT ''"),
        ("requested_field","TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in existing:
            db.execute("ALTER TABLE talent ADD COLUMN "+col+" "+kind)
    db.execute("""CREATE TABLE IF NOT EXISTS incoming_item (
        batch_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        name TEXT NOT NULL,
        org TEXT NOT NULL,
        outcome TEXT NOT NULL,
        talent_id INTEGER,
        review_id INTEGER,
        reason TEXT NOT NULL DEFAULT '',
        processed_at TEXT NOT NULL,
        PRIMARY KEY(batch_id,position)
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS ix_incoming_item_batch
        ON incoming_item(batch_id, outcome)""")
    db.execute("""CREATE TABLE IF NOT EXISTS talent_field(
        talent_id INTEGER NOT NULL, field TEXT NOT NULL,
        PRIMARY KEY(talent_id,field)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS duplicate_review (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL, name TEXT NOT NULL, org TEXT NOT NULL,
        candidate_json TEXT NOT NULL, matched_talent_id INTEGER NOT NULL,
        reason TEXT NOT NULL, resolution TEXT NOT NULL DEFAULT '검토대기',
        created_at TEXT NOT NULL,
        UNIQUE(batch_id,name,org,matched_talent_id)
    )""")
    db.commit()


_ORG_ALIASES={
    "snu":"seoul national university",
    "서울대":"seoul national university",
    "서울대학교":"seoul national university",
    "seoul national university":"seoul national university",
    "kaist":"kaist",
    "한국과학기술원":"kaist",
    "korea advanced institute of science and technology":"kaist",
    "postech":"postech",
    "포항공대":"postech",
    "포항공과대학교":"postech",
    "pohang university of science and technology":"postech",
    "mit":"massachusetts institute of technology",
    "massachusetts institute of technology":"massachusetts institute of technology",
}
def _org_key(org):
    return _ORG_ALIASES.get(norm(org),norm(org))


def _verified_email(person):
    if "email" in json.loads(person.get("edited_fields_json") or "[]"):
        return ""
    mail=norm(person.get("email"))
    source=person.get("email_source") or ""
    urls=person.get("sources",[])
    return mail if mail and source and source in urls else ""


def _classify(incoming,stored):
    """Conservative evidence tiers; names or institution alone never suffice."""
    same_name=bool(norm(incoming.get("name"))) and norm(incoming["name"])==norm(stored.get("name"))
    same_org=_org_key(incoming.get("org"))==_org_key(stored.get("org"))
    ai=profile_ids(incoming.get("sources",[]))
    bi=profile_ids(stored.get("sources",[]))
    # High-confidence individual identities: ORCID, Scholar, etc.
    if ai & bi:
        return ("match" if same_name else "review","고유 연구자 ID 동일"+("" if same_name else " · 이름 충돌"))
    am=_verified_email(incoming)
    bm=_verified_email(stored)
    if am and bm and am==bm:
        return ("match" if same_name else "review","검증된 공개 이메일 일치"+("" if same_name else " · 이름 충돌"))
    if same_name and same_org:
        if ai and bi and not ai.intersection(bi):
            return "review","동명이인 의심: 고유 연구자 ID 불일치"
        aurls={url_key(u) for u in incoming.get("sources",[]) if url_key(u)}
        burls={url_key(u) for u in stored.get("sources",[]) if url_key(u)}
        if aurls and aurls==burls and norm(incoming.get("headline"))==norm(stored.get("headline")):
            return "match","이름·소속·직책·출처 동일"
        return "review","이름·소속은 같으나 개인 식별 근거 불충분"
    return "distinct","식별 단서 없음"


def _as_profile(row):
    obj=dict(row)
    obj["sources"]=json.loads(obj.get("sources_json") or "[]")
    return obj


def _identity_key(db,person):
    """Preserve legacy key_for for familiar profiles; avoid *silent* key collisions."""
    from receiver import key_for
    base=key_for(person)
    if db.execute("SELECT 1 FROM talent WHERE identity_key=?",(base,)).fetchone() is None:
        return base
    # Hidden legacy row or distinct person with old weak name+org key.
    # Never recycle a deleted row; use a fresh per-record key.
    while True:
        candidate=hashlib.sha256((base+"|new-record|"+uuid.uuid4().hex).encode()).hexdigest()
        if db.execute("SELECT 1 FROM talent WHERE identity_key=?",(candidate,)).fetchone() is None:
            return candidate


def _groups(db,tid,person):
    fields=list(dict.fromkeys([*person.get("requested_fields",[]),person.get("requested_field","")]))
    for field in fields:
        if field.strip():
            db.execute("INSERT OR IGNORE INTO talent_field(talent_id,field) VALUES(?,?)",(tid,field.strip()))


def _insert(db,person,now):
    key=_identity_key(db,person)
    cur=db.execute("""INSERT INTO talent (
        identity_key,name,org,headline,domain,location,summary,why_fit,sources_json,
        created_at,updated_at,requested_field,email,email_source
    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key,person["name"],person["org"],person["headline"],person["domain"],
         person["location"],person["summary"],person["why_fit"],json.dumps(person["sources"],ensure_ascii=False),
         now,now,person.get("requested_field",""),person.get("email",""),person.get("email_source","")))
    tid=cur.lastrowid
    _groups(db,tid,person)
    return tid


def _update(db,row,person,now):
    protected=set(json.loads(row["edited_fields_json"] or "[]"))
    choices={
        "org":person["org"],"headline":person["headline"],"domain":person["domain"],
        "location":person["location"],"summary":person["summary"],"why_fit":person["why_fit"],
        "sources_json":json.dumps(list(dict.fromkeys(json.loads(row["sources_json"] or "[]")+person["sources"])),
                                   ensure_ascii=False),
    }
    choices={k:v for k,v in choices.items() if ("sources" if k=="sources_json" else k) not in protected}
    if person.get("email") and not row["email"] and "email" not in protected:
        choices["email"]=person["email"]
        choices["email_source"]=person.get("email_source","")
    if person.get("requested_field") and not row["requested_field"]:
        choices["requested_field"]=person["requested_field"]
    choices["updated_at"]=now
    db.execute("UPDATE talent SET "+", ".join(k+"=?" for k in choices)+" WHERE id=?",
               (*choices.values(),row["id"]))
    _groups(db,row["id"],person)
    return row["id"]


def reconcile(db,batch,people,message_id):
    """Import all records atomically and account for every candidate in the batch."""
    prepare(db)
    now=datetime.now(timezone.utc).isoformat()
    with db:
        if db.execute("SELECT 1 FROM incoming_batch WHERE batch_id=?",(batch,)).fetchone():
            return "duplicate"
        for index,person in enumerate(people):
            active=db.execute("SELECT * FROM talent WHERE deleted_at IS NULL").fetchall()
            matched=[]
            review=[]
            for row in active:
                tier,why=_classify(person,_as_profile(row))
                if tier=="match":matched.append((row,why))
                elif tier=="review":review.append((row,why))
            if len(matched)==1 and not review:
                row,why=matched[0]
                tid=_update(db,row,person,now)
                outcome,review_id,reason="updated",None,why
            elif not matched and not review:
                tid=_insert(db,person,now)
                outcome,review_id,reason="created",None,"새 인재"
            else:
                # Never silently discard an ambiguous identity.
                # Existing human review workflow will expose this in the UI.
                row,why=(review or matched)[0]
                conflict=len(matched)>1 or bool(matched and review)
                reason="여러 인재 기록과 신원 충돌" if conflict else why
                cur=db.execute("""INSERT OR IGNORE INTO duplicate_review
                    (batch_id,name,org,candidate_json,matched_talent_id,reason,created_at)
                    VALUES (?,?,?,?,?,?,?)""",
                    (batch,person["name"],person["org"],json.dumps(person,ensure_ascii=False),
                     row["id"],reason,now))
                if cur.rowcount:
                    review_id=cur.lastrowid
                else:
                    existing=db.execute("""SELECT id FROM duplicate_review
                        WHERE batch_id=? AND name=? AND org=? AND matched_talent_id=?""",
                        (batch,person["name"],person["org"],row["id"])).fetchone()
                    if not existing:raise RuntimeError("Unable to retain review candidate")
                    stored=db.execute("SELECT candidate_json FROM duplicate_review WHERE id=?",
                                      (existing["id"],)).fetchone()
                    if json.loads(stored["candidate_json"])!=person:
                        raise RuntimeError("Two distinct pending reviews share a legacy unique key")
                    review_id=existing["id"]
                outcome,tid="review",None
            db.execute("""INSERT INTO incoming_item
                (batch_id,position,name,org,outcome,talent_id,review_id,reason,processed_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (batch,index,person["name"],person["org"],outcome,tid,review_id,reason,now))
        db.execute("""INSERT INTO incoming_batch (batch_id,message_id,received_at,talent_count)
            VALUES (?,?,?,?)""",(batch,message_id,now,len(people)))
        logged=db.execute("SELECT COUNT(*) FROM incoming_item WHERE batch_id=?",(batch,)).fetchone()[0]
        if logged!=len(people):
            raise RuntimeError("Import tally mismatch")
    return "imported"


def summaries(db,limit=20):
    prepare(db)
    rows=db.execute("""SELECT b.batch_id,b.received_at,b.talent_count,
        SUM(CASE WHEN i.outcome='created' THEN 1 ELSE 0 END) AS created,
        SUM(CASE WHEN i.outcome='updated' THEN 1 ELSE 0 END) AS updated,
        SUM(CASE WHEN i.outcome='review' THEN 1 ELSE 0 END) AS review,
        SUM(CASE WHEN i.outcome='deleted' THEN 1 ELSE 0 END) AS deleted
        FROM incoming_batch b LEFT JOIN incoming_item i ON i.batch_id=b.batch_id
        GROUP BY b.batch_id ORDER BY b.received_at DESC LIMIT ?""",(limit,)).fetchall()
    result=[]
    for r in rows:
        data=dict(r)
        # Historical batches before this change have no per-candidate tracking.
        data["tracked"]=sum(data[k] or 0 for k in ("created","updated","review","deleted"))==data["talent_count"]
        result.append(data)
    return result


def batch_items(db,batch):
    prepare(db)
    return [dict(row) for row in db.execute("""SELECT position,name,org,outcome,talent_id,review_id,reason
        FROM incoming_item WHERE batch_id=? ORDER BY position""",(batch,))]
