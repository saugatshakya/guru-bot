import json
import os
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from db import GuruDB
from llm import PROVIDER_CONFIG, chat_completion
from pdf_ingest import extract_pdf_pages


def _load_env() -> dict[str, str]:
    env = dict(os.environ)
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = _load_env()
DB_PATH = Path(__file__).resolve().parent.parent / "data" / "guru.db"
db = GuruDB(DB_PATH, ENV["FERNET_KEY"])

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


def _tenant_id(interaction: discord.Interaction) -> str:
    return f"guild:{interaction.guild_id}" if interaction.guild_id else f"user:{interaction.user.id}"


def _active_thread_id(interaction: discord.Interaction) -> Optional[str]:
    return str(interaction.channel.id) if isinstance(interaction.channel, discord.Thread) else None


class SetupKeyModal(discord.ui.Modal, title="Configure Your BYOK LLM Key"):
    provider = discord.ui.TextInput(
        label="Provider (gemini, groq, or openai)",
        placeholder="gemini",
        default="gemini",
        max_length=20,
    )
    api_key = discord.ui.TextInput(
        label="API Key (stored encrypted, never logged)",
        placeholder="Paste your API key here...",
        style=discord.TextStyle.short,
        max_length=200,
    )
    model = discord.ui.TextInput(
        label="Model (leave blank for default)",
        required=False,
        placeholder="gemini-2.5-flash / openai/gpt-oss-20b / gpt-4o-mini",
        max_length=80,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        prov = self.provider.value.strip().lower()
        if prov not in PROVIDER_CONFIG:
            await interaction.response.send_message(
                f"Unsupported provider `{prov}`. Choose `gemini`, `groq`, or `openai`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        chosen_model = self.model.value.strip() or PROVIDER_CONFIG[prov]["default_model"]
        try:
            await chat_completion(
                prov,
                self.api_key.value.strip(),
                [{"role": "user", "content": "Reply with OK"}],
                model=chosen_model,
                max_tokens=5,
            )
        except Exception as exc:
            await interaction.followup.send(f"Key validation failed: `{exc}`", ephemeral=True)
            return

        db.save_key(_tenant_id(interaction), prov, self.api_key.value.strip(), chosen_model)
        await interaction.followup.send(
            f"Saved encrypted `{prov}` key (`{chosen_model}`) for this workspace. Upload a PDF with `/learn`!",
            ephemeral=True,
        )


class AnswerModal(discord.ui.Modal, title="Your Answer"):
    user_answer = discord.ui.TextInput(
        label="Explain in your own words",
        style=discord.TextStyle.paragraph,
        placeholder="Type your answer here...",
        max_length=1000,
    )

    def __init__(self, card: dict, creds: dict):
        super().__init__()
        self.card = card
        self.creds = creds

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        prompt = (
            "Grade the student's answer against the reference answer. Return ONLY valid JSON:\n"
            '{"score": 0-5, "feedback": "Concise 2-3 sentence review of what was right, what was missing, and the key takeaway."}\n\n'
            f"Question: {self.card['question']}\n"
            f"Reference Answer (p.{self.card['page_num']}): {self.card['answer']}\n"
            f"Student Answer: {self.user_answer.value.strip()}"
        )
        raw = await chat_completion(
            self.creds["provider"],
            self.creds["api_key"],
            [{"role": "user", "content": prompt}],
            model=self.creds["model"],
            max_tokens=350,
        )
        cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            graded = json.loads(cleaned)
            score = max(0, min(5, int(graded.get("score", 3))))
            feedback = graded.get("feedback", raw)
        except Exception:
            score = 3
            feedback = raw[:500]

        res = db.review_card_sm2(self.card["id"], quality=score)
        badge = "✅" if score >= 3 else "🔁"
        await interaction.followup.send(
            f"{badge} **Score: {score}/5 — {self.card['concept']}** *(p.{self.card['page_num']})*\n"
            f"**Your answer:** {self.user_answer.value.strip()[:300]}\n"
            f"**Review:** {feedback}\n"
            f"*Next SM-2 review in **{res['interval_days']} day(s)**.*"
        )


class QuizView(discord.ui.View):
    def __init__(self, card: dict, creds: dict):
        super().__init__(timeout=300)
        self.card = card
        self.creds = creds

    @discord.ui.button(label="Type Answer ✍️", style=discord.ButtonStyle.primary)
    async def type_answer(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(AnswerModal(self.card, self.creds))

    @discord.ui.button(label="Show Answer", style=discord.ButtonStyle.secondary)
    async def show_answer(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_message(
            f"**Reference Answer ({self.card['concept']}, p.{self.card['page_num']}):**\n{self.card['answer']}",
            ephemeral=True,
        )


class McqView(discord.ui.View):
    def __init__(self, card: dict, options: list[str], correct_idx: int, explanation: str):
        super().__init__(timeout=300)
        self.card = card
        self.options = options
        self.correct_idx = correct_idx
        self.explanation = explanation
        labels = ["A", "B", "C", "D"]
        for idx, _ in enumerate(options[:4]):
            btn = discord.ui.Button(label=labels[idx], style=discord.ButtonStyle.primary)
            btn.callback = self._make_cb(idx)
            self.add_item(btn)

    def _make_cb(self, chosen: int):
        async def callback(interaction: discord.Interaction) -> None:
            is_right = chosen == self.correct_idx
            res = db.review_card_sm2(self.card["id"], quality=5 if is_right else 1)
            letters = ["A", "B", "C", "D"]
            verdict = f"✅ **Correct ({letters[chosen]})!**" if is_right else f"❌ **Picked {letters[chosen]} — Correct is {letters[self.correct_idx]}**"
            await interaction.response.edit_message(
                content=(
                    f"{verdict} — **{self.card['concept']}** *(p.{self.card['page_num']})*\n"
                    f"**Why:** {self.explanation}\n"
                    f"*Next SM-2 review in **{res['interval_days']} day(s)**.*"
                ),
                view=None,
            )

        return callback


@bot.event
async def on_ready() -> None:
    await bot.tree.sync()
    print(f"Guru online as {bot.user}")


@bot.tree.command(name="setup-key", description="Securely add your own Gemini/Groq/OpenAI API key (BYOK)")
async def setup_key(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(SetupKeyModal())


@bot.tree.command(name="learn", description="Upload a PDF: creates a new study thread outside, or adds material inside a thread")
@app_commands.describe(pdf="PDF file (research paper, chapter, notes)")
async def learn(interaction: discord.Interaction, pdf: discord.Attachment) -> None:
    tenant = _tenant_id(interaction)
    creds = db.get_key(tenant)
    if not creds:
        await interaction.response.send_message("Run `/setup-key` first to add your own API key.", ephemeral=True)
        return
    if not pdf.filename.lower().endswith(".pdf"):
        await interaction.response.send_message("Please attach a `.pdf` file.", ephemeral=True)
        return
    await interaction.response.defer()

    pdf_bytes = await pdf.read()
    pages = extract_pdf_pages(pdf_bytes, pdf.filename)
    if not pages:
        await interaction.followup.send("Could not extract text from that PDF.")
        return

    sample = "\n\n".join(f"[p.{p}] {t[:1200]}" for p, t in pages[:6])
    prompt = (
        "Analyze this document excerpt and return ONLY valid JSON with two keys:\n"
        '{"roadmap": [{"step": 1, "concept": "...", "summary": "..."}], '
        '"quiz": [{"concept": "...", "question": "...", "answer": "...", "page_num": 1}]}\n'
        "Include 4-6 roadmap steps and 4-5 active-recall quiz cards.\n\n"
        f"{sample}"
    )
    raw = await chat_completion(
        creds["provider"], creds["api_key"], [{"role": "user", "content": prompt}], model=creds["model"], max_tokens=1200
    )
    cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        parsed = json.loads(cleaned)
    except Exception:
        parsed = {"roadmap": [{"step": 1, "concept": pdf.filename, "summary": raw[:300]}], "quiz": []}

    roadmap = parsed.get("roadmap", [])
    quiz = parsed.get("quiz", [])

    in_thread = isinstance(interaction.channel, discord.Thread)
    if in_thread:
        target_thread = interaction.channel
        thread_id = str(target_thread.id)
        doc_id = db.add_document(tenant, pdf.filename, pages, json.dumps(roadmap), thread_id=thread_id)
        if quiz:
            db.add_quiz_cards(tenant, doc_id, quiz, thread_id=thread_id)
        docs = db.get_thread_docs(tenant, thread_id)
        lines = [
            f"📎 **Added `{pdf.filename}` to this study thread** ({len(docs)} total material(s), +{len(quiz)} quiz cards)\n**New Roadmap Additions:**"
        ]
        for item in roadmap[:6]:
            lines.append(f"**{item.get('step', '•')}. {item.get('concept', '')}** — {item.get('summary', '')}")
        lines.append("\nContinue with `/teach <topic>`, `/roadmap`, or `/quiz` right here!")
        await interaction.followup.send("\n".join(lines)[:1950])
        return

    # Outside a thread: create a dedicated study thread for this topic
    starter = await interaction.followup.send(
        f"📘 **New Study Space:** `{pdf.filename}` ({len(pages)} sections, {len(quiz)} quiz cards) — jump into the thread below!",
        wait=True,
    )
    thread_name = f"📘 {pdf.filename.rsplit('.', 1)[0][:90]}"
    thread = await starter.create_thread(name=thread_name)
    thread_id = str(thread.id)
    doc_id = db.add_document(tenant, pdf.filename, pages, json.dumps(roadmap), thread_id=thread_id)
    if quiz:
        db.add_quiz_cards(tenant, doc_id, quiz, thread_id=thread_id)

    lines = [f"🗺️ **Study Roadmap for `{pdf.filename}`:**"]
    for item in roadmap[:6]:
        lines.append(f"**{item.get('step', '•')}. {item.get('concept', '')}** — {item.get('summary', '')}")
    lines.append("\nInside this thread you can:\n• Upload more PDFs with `/learn` to add material to this same topic\n• Run `/teach <topic>` or `/quiz` scoped to this thread!")
    await thread.send("\n".join(lines)[:1950])


@bot.tree.command(name="roadmap", description="Show the study roadmap for this thread (or latest document)")
async def roadmap(interaction: discord.Interaction) -> None:
    docs = db.get_thread_docs(_tenant_id(interaction), _active_thread_id(interaction))
    if not docs:
        await interaction.response.send_message("No PDFs indexed here yet. Upload one with `/learn`!", ephemeral=True)
        return
    lines = [f"🗺️ **Study Materials ({len(docs)}):** " + ", ".join(f"`{d['title']}`" for d in docs)]
    for d in docs[-2:]:
        lines.append(f"\n**`{d['title']}`:**")
        for item in json.loads(d["roadmap_json"]):
            lines.append(f"**{item.get('step', '•')}. {item.get('concept', '')}** — {item.get('summary', '')}")
    await interaction.response.send_message("\n".join(lines)[:1950])


@bot.tree.command(name="teach", description="Explain a topic from this thread's PDFs using the Feynman technique")
@app_commands.describe(topic="Concept or question from this thread's materials")
async def teach(interaction: discord.Interaction, topic: str) -> None:
    tenant = _tenant_id(interaction)
    creds = db.get_key(tenant)
    if not creds:
        await interaction.response.send_message("Run `/setup-key` first.", ephemeral=True)
        return
    docs = db.get_thread_docs(tenant, _active_thread_id(interaction))
    if not docs:
        await interaction.response.send_message("No materials in this thread yet—upload a PDF with `/learn`!", ephemeral=True)
        return
    await interaction.response.defer()
    hits = db.search_chunks(tenant, topic, doc_ids=[d["id"] for d in docs], limit=6)
    context = "\n\n".join(f"[{h['title']} · Page {h['page_num']}] {h['content']}" for h in hits)
    reply = await chat_completion(
        creds["provider"],
        creds["api_key"],
        [
            {
                "role": "system",
                "content": "You are Guru, a sharp Feynman-style tutor. Explain clearly with an intuition, concrete example, and cite [Document · Page X] from the provided excerpts only.",
            },
            {"role": "user", "content": f"Topic: {topic}\n\nExcerpts:\n{context}"},
        ],
        model=creds["model"],
        max_tokens=900,
    )
    await interaction.followup.send(reply[:1950])


@bot.tree.command(name="quiz", description="Practice active recall scoped to this thread's materials")
@app_commands.describe(mode="Choose 'open' (type answer & get graded) or 'mcq' (A/B/C/D choices)")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Open Answer (Type & Get Graded)", value="open"),
        app_commands.Choice(name="Multiple Choice (A/B/C/D)", value="mcq"),
    ]
)
async def quiz(interaction: discord.Interaction, mode: str = "open") -> None:
    tenant = _tenant_id(interaction)
    creds = db.get_key(tenant)
    if not creds:
        await interaction.response.send_message("Run `/setup-key` first.", ephemeral=True)
        return
    card = db.get_due_card(tenant, thread_id=_active_thread_id(interaction))
    if not card:
        await interaction.response.send_message("No quiz cards in this thread yet—upload a PDF with `/learn`!", ephemeral=True)
        return

    if mode == "mcq":
        await interaction.response.defer()
        prompt = (
            "Turn this flashcard into a crisp 4-option multiple-choice question. Return ONLY valid JSON:\n"
            '{"question": "...", "options": ["...", "...", "...", "..."], "correct_index": 0, "explanation": "..."}\n\n'
            f"Concept: {card['concept']}\nQuestion: {card['question']}\nReference Answer: {card['answer']}"
        )
        raw = await chat_completion(
            creds["provider"], creds["api_key"], [{"role": "user", "content": prompt}], model=creds["model"], max_tokens=500
        )
        cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            mcq = json.loads(cleaned)
            opts = mcq["options"][:4]
            c_idx = int(mcq["correct_index"])
            expl = mcq["explanation"]
            q_text = mcq["question"]
        except Exception:
            await interaction.followup.send(
                f"🧠 **Active Recall — {card['concept']}** *(p.{card['page_num']})*\n\n{card['question']}",
                view=QuizView(card, creds),
            )
            return

        letters = ["A", "B", "C", "D"]
        opts_txt = "\n".join(f"**{letters[i]}.** {opt}" for i, opt in enumerate(opts))
        await interaction.followup.send(
            f"🧠 **MCQ — {card['concept']}** *(p.{card['page_num']})*\n\n{q_text}\n\n{opts_txt}",
            view=McqView(card, opts, c_idx, expl),
        )
        return

    await interaction.response.send_message(
        f"🧠 **Active Recall — {card['concept']}** *(p.{card['page_num']})*\n\n{card['question']}",
        view=QuizView(card, creds),
    )


if __name__ == "__main__":
    bot.run(ENV["DISCORD_BOT_TOKEN"])
