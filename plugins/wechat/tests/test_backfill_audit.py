import importlib.util
import time
from pathlib import Path

from beeper_personal.archive import Archive

path = Path(__file__).resolve().parents[1] / "scripts/verify_backfill.py"
spec = importlib.util.spec_from_file_location("verify_backfill", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_no_false_positive_and_no_private_data(tmp_path):
    a = Archive(tmp_path / "local.db")
    try:
        db = a.db
        a.meta(heartbeat=int(time.time()), ws="online")
        assert not module.audit(db)["complete"]
        with db:
            db.execute("INSERT INTO accounts(account_id,network) VALUES('secret','WeChat')")
            db.execute("INSERT INTO chats(account_id,id) VALUES('secret','room')")
        pending = module.audit(db)
        assert not pending["complete"] and pending["accounts"][0]["remaining"] == 1
        with db:
            db.execute("UPDATE chats SET backfilled=1")
            db.execute("""INSERT INTO messages(account_id,chat_id,id,timestamp,ts,text)
                         VALUES('secret','room','1','2025-01-02T00:00:00Z',123,'secret')""")
        result = module.audit(db)
        assert result["passed"] and result["visible_messages"] == {"WeChat": 1}
        assert "secret" not in str(result)
        with db:
            db.execute("UPDATE messages SET deleted=1")
        assert not module.audit(db)["passed"]
    finally:
        a.close()
