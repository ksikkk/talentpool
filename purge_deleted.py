"""One-time purge of historical soft-deleted talents.

Default mode is a read-only preview. To perform irreversible deletion, run:
  python purge_deleted.py --apply

Run only after backing up the actual INTERNAL_DB_PATH SQLite database.
"""
import argparse
from management import database, hard_delete_talent


def main():
    parser=argparse.ArgumentParser(description="Permanently purge old soft-deleted talents")
    parser.add_argument("--apply",action="store_true",help="Irreversibly delete hidden talents and their related records")
    args=parser.parse_args()
    db=database()
    try:
        rows=db.execute("""SELECT id,name,org,deleted_at FROM talent
            WHERE deleted_at IS NOT NULL ORDER BY id""").fetchall()
        print("Historically deleted records:",len(rows))
        for r in rows:
            print(f"ID {r['id']} | {r['name']} | {r['org']} | deleted {r['deleted_at']}")
        if not args.apply:
            print("DRY RUN ONLY: No record deleted. Back up DB and rerun with --apply.")
            return
        deleted=0
        for r in rows:
            if hard_delete_talent(db,r["id"],include_hidden=True):
                deleted+=1
        print("Permanently purged:",deleted)
    finally:
        db.close()


if __name__=="__main__":
    main()
