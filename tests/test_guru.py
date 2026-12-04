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

    assert db.get_key("guild:111")["api_key"] == "secret-key-alpha"
    assert db.get_key("guild:222")["api_key"] == "secret-key-beta"
    assert db.get_key("guild:999") is None


def test_thread_scoped_multi_pdf_and_isolation(tmp_path: Path):
    key = Fernet.generate_key().decode()
    db = GuruDB(tmp_path / "test.db", key)
    d1 = db.add_document("guild:111", "attention.pdf", [(1, "Self-attention scales quadratically.")], json.dumps([]), thread_id="t1")
    d2 = db.add_document("guild:111", "flash_attn.pdf", [(2, "FlashAttention tiles SRAM for IO-aware attention.")], json.dumps([]), thread_id="t1")
    d3 = db.add_document("guild:111", "german_a1.pdf", [(1, "Der, die, das are German articles.")], json.dumps([]), thread_id="t2")

    t1_docs = db.get_thread_docs("guild:111", thread_id="t1")
    t2_docs = db.get_thread_docs("guild:111", thread_id="t2")
    assert [d["id"] for d in t1_docs] == [d1, d2]
    assert [d["id"] for d in t2_docs] == [d3]

    hits_t1 = db.search_chunks("guild:111", "SRAM attention", doc_ids=[d["id"] for d in t1_docs])
    assert any("FlashAttention" in h["content"] for h in hits_t1)
    assert all("German" not in h["content"] for h in hits_t1)


def test_sm2_and_card_rotation(tmp_path: Path):
    key = Fernet.generate_key().decode()
    db = GuruDB(tmp_path / "test.db", key)
    d1 = db.add_document("guild:111", "notes.pdf", [(1, "Sample")], json.dumps([]), thread_id="t1")
    db.add_quiz_cards(
        "guild:111",
        d1,
        [
            {"concept": "C1", "question": "Q1?", "answer": "A1", "page_num": 1},
            {"concept": "C2", "question": "Q2?", "answer": "A2", "page_num": 2},
        ],
        thread_id="t1",
    )
    c1 = db.get_due_card("guild:111", thread_id="t1")
    c2 = db.get_due_card("guild:111", thread_id="t1")
    assert c1["concept"] != c2["concept"]

    r1 = db.review_card_sm2(c1["id"], quality=5)
    assert r1["interval_days"] == 1
    r2 = db.review_card_sm2(c1["id"], quality=5)
    assert r2["interval_days"] == 6
    r3 = db.review_card_sm2(c1["id"], quality=1)
    assert r3["interval_days"] == 1
