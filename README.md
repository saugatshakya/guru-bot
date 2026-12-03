# Guru — Multi-Tenant BYOK Discord Study Companion

Upload any PDF (research paper, textbook chapter, or notes) in Discord and master it with **structural PDF parsing (`opendataloader-pdf`)**, **Feynman-style explanations with page citations**, and **SM-2 spaced-repetition quizzes**—using your own **encrypted BYOK API key** (`Gemini`, `Groq`, or `OpenAI`).

[**Add Guru to Your Discord Server ↗**](https://discord.com/oauth2/authorize?client_id=1578051069605322862&permissions=2048&integration_type=0&scope=bot%20applications.commands)

---

## Architecture

```mermaid
flowchart LR
    U["Discord User / Server"] -->|"Slash Commands (/setup-key, /learn, /teach, /quiz)"| B["discord.py Bot"]
    B -->|"/setup-key Ephemeral Modal"| K["Fernet-Encrypted BYOK Store (SQLite WAL)"]
    B -->|"/learn PDF"| P["opendataloader-pdf + pypdf Fallback"]
    P --> F["SQLite FTS5 Page-Indexed Chunks (Per-Tenant)"]
    B -->|"/teach & /quiz"| L["Multi-Provider Async LLM Client (Gemini / Groq / OpenAI)"]
    L --> S["SM-2 Spaced-Repetition Scheduler"]
```

## Slash Commands
* **`/setup-key`** — Opens a private Discord modal to save your `gemini`, `groq`, or `openai` API key (validated live and encrypted at rest with Fernet).
* **`/learn <pdf>`** — Parses your PDF with `opendataloader-pdf`, indexes sections into SQLite FTS5, generates a structured study roadmap, and creates active-recall flashcards.
* **`/roadmap`** — Displays the concept roadmap for your latest uploaded PDF.
* **`/teach <topic>`** — Retrieves relevant PDF chunks via FTS5 and teaches the concept using the Feynman technique with `[Page X]` citations.
* **`/quiz`** — Serves due flashcards with interactive **`Show Answer`**, **`Got It ✓`**, and **`Review Soon ↻`** buttons backed by the **SM-2** algorithm.

## Run Locally
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
pytest -v
python src/bot.py
```
