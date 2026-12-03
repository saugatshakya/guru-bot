import json
import os
from pathlib import Path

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
            f"Saved encrypted `{prov}` key (`{chosen_model}`) for this workspace. Try `/learn` with a PDF!",
            ephemeral=True,
        )


class QuizView(discord.ui.View):
    def __init__(self, card: dict):
        super().__init__(timeout=300)
        self.card = card

    @discord.ui.button(label="Show Answer", style=discord.ButtonStyle.secondary)
    async def show_answer(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_message(
            f"**Answer ({self.card['concept']}, p.{self.card['page_num']}):**\n{self.card['answer']}",
            ephemeral=True,
        )

    @discord.ui.button(label="Got It ✓", style=discord.ButtonStyle.success)
    async def got_it(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        res = db.review_card_sm2(self.card["id"], quality=5)
        await interaction.response.edit_message(
            content=f"✅ Mastered **{self.card['concept']}**! Next SM-2 review in **{res['interval_days']} day(s)**.",
            view=None,
        )

    @discord.ui.button(label="Review Soon ↻", style=discord.ButtonStyle.danger)
    async def review_soon(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        res = db.review_card_sm2(self.card["id"], quality=1)
        await interaction.response.edit_message(
            content=f"🔁 Queued **{self.card['concept']}** for re-review in **{res['interval_days']} day**.",
            view=None,
        )


@bot.event
async def on_ready() -> None:
    await bot.tree.sync()
    print(f"Guru online as {bot.user}")


@bot.tree.command(name="setup-key", description="Securely add your own Gemini/Groq/OpenAI API key (BYOK)")
async def setup_key(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(SetupKeyModal())


@bot.tree.command(name="learn", description="Upload a PDF to build a concept roadmap and active-recall quiz deck")
@app_commands.describe(pdf="PDF file (research paper, chapter, notes)")
async def learn(interaction: discord.Interaction, pdf: discord.Attachment) -> None:
    creds = db.get_key(_tenant_id(interaction))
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
    doc_id = db.add_document(_tenant_id(interaction), pdf.filename, pages, json.dumps(roadmap))
    if quiz:
        db.add_quiz_cards(_tenant_id(interaction), doc_id, quiz)

    lines = [f"📘 **Indexed `{pdf.filename}`** ({len(pages)} sections, {len(quiz)} quiz cards)\n**Study Roadmap:**"]
    for item in roadmap[:6]:
        lines.append(f"**{item.get('step', '•')}. {item.get('concept', '')}** — {item.get('summary', '')}")
    lines.append("\nRun `/teach <topic>` to learn a concept or `/quiz` to test yourself!")
    await interaction.followup.send("\n".join(lines)[:1950])


@bot.tree.command(name="roadmap", description="Show the study roadmap for your latest uploaded PDF")
async def roadmap(interaction: discord.Interaction) -> None:
    doc = db.get_latest_doc(_tenant_id(interaction))
    if not doc:
        await interaction.response.send_message("No PDFs indexed yet. Upload one with `/learn`!", ephemeral=True)
        return
    items = json.loads(doc["roadmap_json"])
    lines = [f"🗺️ **Roadmap for `{doc['title']}`:**"]
    for item in items:
        lines.append(f"**{item.get('step', '•')}. {item.get('concept', '')}** — {item.get('summary', '')}")
    await interaction.response.send_message("\n".join(lines)[:1950])


@bot.tree.command(name="teach", description="Explain a topic from your PDF using the Feynman technique with page citations")
@app_commands.describe(topic="Concept or question from your latest PDF")
async def teach(interaction: discord.Interaction, topic: str) -> None:
    creds = db.get_key(_tenant_id(interaction))
    if not creds:
        await interaction.response.send_message("Run `/setup-key` first.", ephemeral=True)
        return
    doc = db.get_latest_doc(_tenant_id(interaction))
    if not doc:
        await interaction.response.send_message("Upload a PDF with `/learn` first.", ephemeral=True)
        return
    await interaction.response.defer()
    hits = db.search_chunks(_tenant_id(interaction), doc["id"], topic, limit=5)
    context = "\n\n".join(f"[Page {h['page_num']}] {h['content']}" for h in hits)
    reply = await chat_completion(
        creds["provider"],
        creds["api_key"],
        [
            {
                "role": "system",
                "content": "You are Guru, a sharp Feynman-style tutor. Explain clearly with an intuition, concrete example, and cite [Page X] from the provided excerpts only.",
            },
            {"role": "user", "content": f"Document: {doc['title']}\nTopic: {topic}\n\nExcerpts:\n{context}"},
        ],
        model=creds["model"],
        max_tokens=900,
    )
    await interaction.followup.send(reply[:1950])


@bot.tree.command(name="quiz", description="Practice active recall with SM-2 spaced repetition")
async def quiz(interaction: discord.Interaction) -> None:
    card = db.get_due_card(_tenant_id(interaction))
    if not card:
        await interaction.response.send_message("No quiz cards yet—upload a PDF with `/learn` first!", ephemeral=True)
        return
    await interaction.response.send_message(
        f"🧠 **Active Recall — {card['concept']}** *(p.{card['page_num']})*\n\n{card['question']}",
        view=QuizView(card),
    )


if __name__ == "__main__":
    bot.run(ENV["DISCORD_BOT_TOKEN"])
