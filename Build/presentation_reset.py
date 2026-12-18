"""Reset presentation workspaces (Q3 snapshot-restore).

Live Demo SID: s-2f28b15a — opens steps1-2 EMPTY look, DB keeps L1-2 2/3
(m_ethics, m_ict), m_islam open, 1 pre-link (hidden until L4).
Content: Week_1.pdf (Introduction to ICT & Islam; agent-extracted).
Run: python3 presentation_reset.py
"""
from app import store
import sqlite3

SID = "s-2f28b15a"
UID = 32

def main():
    # open at Materials (empty look via node gate); DB keeps L1-2 progress
    store.set_stage(SID, "steps1-2")
    con = sqlite3.connect("app/cognimap.db")
    # wipe scenarios + L3/L5 trail for fresh generate/probe demo
    con.execute("DELETE FROM scenarios WHERE session_id=?", (SID,))
    con.execute("DELETE FROM trail WHERE session_id=? AND stage IN ('L3','L5')", (SID,))
    # Test Confirm adds live rows (c1-... etc) — prune back to frozen 3 mains.
    con.execute("DELETE FROM concepts WHERE session_id=? AND id NOT IN ('m_ict','m_ethics','m_islam')", (SID,))
    con.execute("DELETE FROM trail WHERE session_id=? AND concept_id IS NOT NULL AND concept_id NOT IN ('m_ict','m_ethics','m_islam')", (SID,))
    # keep only pre-fill link m_ict->m_ethics
    con.execute("DELETE FROM links WHERE session_id=? AND NOT (a_id='m_ict' AND b_id='m_ethics')", (SID,))
    # ensure pre-fill exists
    rows = con.execute("SELECT id FROM links WHERE session_id=?", (SID,)).fetchall()
    con.commit()
    con.close()
    if not rows:
        store.set_stage(SID, "L4")
        try:
            store.create_link(SID, "m_ict", "m_ethics", "leads to", user_id=UID, is_preset=True)
        except ValueError:
            pass
        store.set_stage(SID, "steps1-2")
    # ensure 2/3 L1-2 passes, m_islam open (delete any m_islam L1-2 rows)
    con2 = sqlite3.connect("app/cognimap.db")
    con2.execute("DELETE FROM trail WHERE session_id=? AND concept_id='m_islam' AND stage='L1-2'", (SID,))
    con2.commit()
    con2.close()
    # re-add passes if missing (idempotent: record overwrites via delete+insert)
    # check status, re-record only if missing
    st = store.l12_status(SID)
    if "m_ethics" not in st.get("completed_ids", []):
        store.record_l12_attempt(SID, UID, "m_ethics",
            "When technology creates a dilemma, ethical computing means choosing right over wrong on principle, weighing benefits against harm to people.",
            True, "Accurate", "Own words", "Nice work.", "")
    if "m_ict" not in st.get("completed_ids", []):
        store.record_l12_attempt(SID, UID, "m_ict",
            "ICT touches almost everything in life; the benefits are clear, but its negative effects are what we must solve.",
            True, "Accurate", "Own words", "Good paraphrase.", "")
    print("reset done:", store.get_session(SID)["stage"], store.l12_status(SID), store.list_links(SID))

if __name__ == "__main__":
    main()
