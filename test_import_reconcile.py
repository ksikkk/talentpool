import hashlib
import hmac
import json
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from receiver import connect_db,import_mail
from import_reconcile import summaries,batch_items
from duplicate_review import pending,resolve

SECRET="the-test-secret-with-enough-length-123456789"
SENDER="approved@example.org"

def person(name,org,source,email=""):
    p={"name":name,"org":org,"headline":"Researcher","domain":"HBM","location":"",
       "summary":"Public research","why_fit":"Related topic","sources":[source]}
    if email:
        p.update(email=email,email_source=source)
    return p

def message(people,batch):
    data={"schema_version":2,"kind":"talentpool_handoff","batch_id":batch,
          "sent_at":"2026-12-16T00:00:00Z","talents":people}
    text=json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(",",":"))
    msg=EmailMessage()
    msg["From"]=SENDER
    msg["To"]="jobinfo@samsung.com"
    msg["Subject"]="[TALENTPOOL-IMPORT] "+batch
    msg["X-Talentpool-Signature"]="sha256="+hmac.new(SECRET.encode(),text.encode(),hashlib.sha256).hexdigest()
    msg.set_content("TALENTPOOL_JSON_V2\n"+text)
    msg.add_attachment(text.encode(),maintype="application",subtype="json",filename="talentpool.json")
    return msg.as_bytes()

class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db=connect_db(Path(self.temp.name)/"talent.db")
        self.addCleanup(self.db.close)

    def test_all_six_distinct_created_with_exact_per_person_counts(self):
        people=[person("Researcher "+str(i),"Institution "+str(i),
                       "https://university.edu/profile/"+str(i)) for i in range(6)]
        b="a"*32
        self.assertEqual(import_mail(self.db,message(people,b),SECRET,SENDER),"imported")
        report=summaries(self.db)[0]
        self.assertEqual((report["talent_count"],report["created"],report["updated"],report["review"]),(6,6,0,0))
        self.assertTrue(report["tracked"])
        self.assertEqual(len(batch_items(self.db,b)),6)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM talent").fetchone()[0],6)

    def test_same_person_two_sources_not_silently_merged_by_name_and_org(self):
        a=person("Same Name","Same University","https://university.edu/alpha")
        b=person("Same Name","Same University","https://university.edu/beta")
        batch="b"*32
        self.assertEqual(import_mail(self.db,message([a,b],batch),SECRET,SENDER),"imported")
        r=summaries(self.db)[0]
        self.assertEqual((r["created"],r["review"]), (1,1))
        self.assertEqual(len(pending(self.db)),1)
        review_id=pending(self.db)[0]["id"]
        self.assertTrue(resolve(self.db,review_id,"distinct"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM talent").fetchone()[0],2)
        self.assertEqual(summaries(self.db)[0]["created"],2)

    def test_match_existing_by_researcher_id_even_if_org_changes(self):
        a=person("Researcher A","Old University","https://orcid.org/0000-0001-1234-567X")
        b=person("Researcher A","New University","https://orcid.org/0000-0001-1234-567X")
        import_mail(self.db,message([a],"c"*32),SECRET,SENDER)
        import_mail(self.db,message([b],"d"*32),SECRET,SENDER)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM talent").fetchone()[0],1)
        self.assertEqual(summaries(self.db)[0]["updated"],1)
        self.assertEqual(self.db.execute("SELECT org FROM talent").fetchone()[0],"New University")

    def test_verified_email_same_name_identifies_existing(self):
        a=person("Same Person","School A","https://example.edu/a","person@school.edu")
        b=person("Same Person","School B","https://example.edu/b","person@school.edu")
        import_mail(self.db,message([a],"e"*32),SECRET,SENDER)
        import_mail(self.db,message([b],"f"*32),SECRET,SENDER)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM talent").fetchone()[0],1)
        self.assertEqual(summaries(self.db)[0]["updated"],1)

    def test_historical_soft_deleted_key_cannot_swallow_reimport(self):
        p=person("Legacy","School","https://example.edu/a")
        from import_reconcile import prepare
        prepare(self.db)
        self.db.execute("""INSERT INTO talent(identity_key,name,org,headline,domain,location,summary,
            why_fit,sources_json,created_at,updated_at,deleted_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (hashlib.sha256("legacy|school".encode()).hexdigest(),"Legacy","School",
             "Researcher","HBM","","","",json.dumps(["https://example.edu/a"]),
             "2025-01-01","2025-01-01","2025-02-01"))
        self.db.commit()
        batch="1"*32
        import_mail(self.db,message([p],batch),SECRET,SENDER)
        rows=self.db.execute("SELECT deleted_at FROM talent ORDER BY id").fetchall()
        self.assertEqual(len(rows),2)
        self.assertIsNone(rows[-1]["deleted_at"])
        self.assertEqual(summaries(self.db)[0]["created"],1)

    def test_korean_university_aliases_are_compared_without_silent_merging(self):
        a=person("연구자","서울대학교","https://example.edu/one")
        b=person("연구자","SNU","https://example.edu/two")
        import_mail(self.db,message([a],"3"*32),SECRET,SENDER)
        import_mail(self.db,message([b],"4"*32),SECRET,SENDER)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM talent").fetchone()[0],1)
        self.assertEqual(summaries(self.db)[0]["review"],1)
        self.assertEqual(len(pending(self.db)),1)

    def test_six_imported_reports_are_separate_from_strong_existing_identity(self):
        already=person("Existing","Old Lab","https://orcid.org/0000-0001-1234-567X")
        import_mail(self.db,message([already],"5"*32),SECRET,SENDER)
        people=[person("New "+str(i),"University","https://example.edu/"+str(i))
                for i in range(5)]
        people.append(person("Existing","New Lab","https://orcid.org/0000-0001-1234-567X"))
        batch="6"*32
        import_mail(self.db,message(people,batch),SECRET,SENDER)
        result=summaries(self.db)[0]
        self.assertEqual((result["talent_count"],result["created"],result["updated"],result["review"]),(6,5,1,0))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM talent").fetchone()[0],6)

    def test_repeated_batch_is_idempotent_and_auditable(self):
        p=person("Researcher","School","https://example.edu/a")
        batch="2"*32
        self.assertEqual(import_mail(self.db,message([p],batch),SECRET,SENDER),"imported")
        self.assertEqual(import_mail(self.db,message([p],batch),SECRET,SENDER),"duplicate")
        self.assertEqual(len(batch_items(self.db,batch)),1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM talent").fetchone()[0],1)

if __name__=="__main__":
    unittest.main()
