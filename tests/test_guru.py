import json
import sys
from pathlib import Path

from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from db import GuruDB


def test_byok_encryption_and_tenant_isolation(tmp_path: Path):
    key = Fernet.generate_key().decode()
    db = GuruDB(tmp_path / "test.db", key)
    db.save_key("guild:111", "gemini", "secret-key-alpha", "gemini-2.5-flash")
    db.save_key("guild:222", "groq", "secret-key-beta", "openai/gpt-oss-20b")

    k1 = db.get_key("guild:111")
    k2 = db.get_key("guild:222")
    assert k1["api_key"] == "secret-key-alpha"
    assert k2["api_key"] == "secret-key-beta"
    assert db.get_key("guild:999") is None


def test_fts5_search_and_isolation(tmp_path: Path):
    key = Fernet.generate_key().decode()
    db = GuruDB(tmp_path / "test.db", key)
    d1 = db.add_document("guild:111", "paper_a.pdf", [(1, "Attention mechanisms scale quadratically.")], json.dumps([]))
    d2 = db.add_document("guild:222", "paper_b.pdf", [(1, "Gradient descent optimizes convex functions.")], json.dumps([]))

    hits_1 = db.search_chunks("guild:111", d1, "Attention")
    assert len(hits_1) == 1
    assert "Attention" in hits_1[0]["content"]
    assert db.search_chunks("guild:111", d2, "Gradient") == []


def test_sm2_spaced_repetition(tmp_path: Path):
    key = Fernet.generate_key().decode()
    db = GuruDB(tmp_path / "test.db", key)
    d1 = db.add_document("guild:111", "notes.pdf", [(1, "Sample")], json.dumps([]))
    db.add_quiz_cards("guild:111", d1, [{"concept": "SM-2", "question": "What?", "answer": "SRS", "page_num": 1}])
    card = db.get_due_card("guild:111")
    assert card is not None

    r1 = db.review_card_sm2(card["id"], quality=5)
    assert r1["interval_days"] == 1
    r2 = db.review_card_sm2(card["id"], quality=5)
    assert r2["interval_days"] == 6
    r3 = db.review_card_sm2(card["id"], quality=1)
    assert r3["interval_days"] == 1
