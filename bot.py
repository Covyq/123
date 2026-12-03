import logging
import os
import secrets
import sqlite3
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
RULES = (
    "Нажми «Участвовать» до окончания розыгрыша. "
    "У каждого участника один шанс. Победитель выбирается случайно "
    "из списка записавшихся. Ключ передаёт модератор в личных сообщениях."
)


class GiveawayStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS giveaways (
                message INTEGER PRIMARY KEY, channel INTEGER NOT NULL,
                prize TEXT NOT NULL, platform TEXT NOT NULL, cover TEXT,
                deadline INTEGER NOT NULL, closed INTEGER NOT NULL DEFAULT 0,
                winner INTEGER, published INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS entries (
                message INTEGER NOT NULL, member INTEGER NOT NULL,
                PRIMARY KEY (message, member)
            );
        """)

    def enroll(self, message, member):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT deadline, closed FROM giveaways WHERE message = ?", (message,)
            ).fetchone()
            if row is None or row["closed"] or row["deadline"] <= time.time():
                return "Приём заявок закрыт."
            result = self.db.execute(
                "INSERT OR IGNORE INTO entries VALUES (?, ?)", (message, member)
            )
            return "Ты участвуешь!" if result.rowcount else "Ты уже участвуешь."

    def finish(self, message):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM giveaways WHERE message = ?", (message,)
            ).fetchone()
            entrants = self.db.execute(
                "SELECT member FROM entries WHERE message = ?", (message,)
            ).fetchall()
            winner = row["winner"]
            if not row["closed"]:
                winner = secrets.choice(entrants)["member"] if entrants else None
                self.db.execute(
                    "UPDATE giveaways SET closed = 1, winner = ? WHERE message = ?",
                    (winner, message),
                )
            return winner, len(entrants)


def card(prize, platform, deadline, cover, *, result=None):
    embed = discord.Embed(
        title=f"🎁 Розыгрыш Авалона · {prize}",
        description=f"**Активация:** {platform}\n**Итоги:** <t:{deadline}:F> · <t:{deadline}:R>",
        colour=0x9E773C,
    )
    if cover:
        embed.set_image(url=cover)
    if result is None:
        embed.add_field(name="Как вступить", value="Нажми «Участвовать» под карточкой.")
    else:
        winner, count = result
        outcome = f"Победитель — <@{winner}>! Модератор передаст ключ в личке." if winner else "Заявок не было."
        embed.add_field(name="Итоги розыгрыша", value=f"{outcome}\nЗаявок: {count}")
    return embed


class EntryButtons(discord.ui.View):
    def __init__(self, store):
        super().__init__(timeout=None)
        self.store = store

    @discord.ui.button(label="Участвовать", style=discord.ButtonStyle.success,
                       custom_id="avalon:giveaway:join", emoji="🎟️")
    async def join(self, interaction, button):
        reply = self.store.enroll(interaction.message.id, interaction.user.id)
        await interaction.response.send_message(reply, ephemeral=True)

    @discord.ui.button(label="Правила", style=discord.ButtonStyle.secondary,
                       custom_id="avalon:giveaway:rules")
    async def rules(self, interaction, button):
        await interaction.response.send_message(RULES, ephemeral=True)


class Avalon(discord.Client):
    def __init__(self, guild, channel, store):
        super().__init__(intents=discord.Intents.none(), allowed_mentions=discord.AllowedMentions.none())
        self.guild = discord.Object(id=guild)
        self.channel_id = channel
        self.store = store
        self.tree = app_commands.CommandTree(self)
        self.tree.command(name="розыгрыш", description="Опубликовать розыгрыш игры", guild=self.guild)(self.create)

    async def setup_hook(self):
        self.add_view(EntryButtons(self.store))
        await self.tree.sync(guild=self.guild)
        self.close_due.start()

    @tasks.loop(seconds=15)
    async def close_due(self):
        rows = self.store.db.execute(
            "SELECT * FROM giveaways WHERE published = 0 AND deadline <= ?", (int(time.time()),)
        ).fetchall()
        for row in rows:
            result = self.store.finish(row["message"])
            message = self.get_partial_messageable(row["channel"]).get_partial_message(row["message"])
            try:
                await message.edit(embed=card(row["prize"], row["platform"], row["deadline"],
                                              row["cover"], result=result), view=None)
            except discord.NotFound:
                logging.warning("Карточка %s удалена. Итог остался в базе.", row["message"])
            except discord.HTTPException:
                logging.exception("Не удалось обновить карточку %s. Повторю.", row["message"])
                continue
            with self.store.db:
                self.store.db.execute("UPDATE giveaways SET published = 1 WHERE message = ?", (row["message"],))

    @close_due.before_loop
    async def wait_until_ready_for_draws(self):
        await self.wait_until_ready()

    @app_commands.rename(prize="игра", minutes="минуты", platform="платформа", cover="обложка")
    @app_commands.describe(cover="Прямая HTTPS-ссылка на картинку")
    @app_commands.default_permissions(manage_messages=True)
    async def create(self, interaction: discord.Interaction,
                     prize: app_commands.Range[str, 1, 150],
                     minutes: app_commands.Range[int, 1, 43200],
                     platform: app_commands.Range[str, 1, 80] = "Steam",
                     cover: app_commands.Range[str, 1, 1024] | None = None):
        if not interaction.permissions.manage_messages:
            await interaction.response.send_message("Команда доступна модераторам с правом «Управлять сообщениями».", ephemeral=True)
            return
        if interaction.channel_id != self.channel_id:
            await interaction.response.send_message(f"Используй команду в <#{self.channel_id}>.", ephemeral=True)
            return
        if cover and not cover.startswith("https://"):
            await interaction.response.send_message("Для обложки нужна HTTPS-ссылка.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        deadline = int(time.time()) + minutes * 60
        message = None
        try:
            message = await interaction.channel.send(embed=card(prize, platform, deadline, cover))
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO giveaways(message, channel, prize, platform, cover, deadline) VALUES (?, ?, ?, ?, ?, ?)",
                    (message.id, message.channel.id, prize, platform, cover, deadline),
                )
        except (discord.HTTPException, sqlite3.Error):
            logging.exception("Не удалось создать розыгрыш.")
            if message:
                try:
                    await message.delete()
                except discord.HTTPException:
                    logging.exception("Не удалось убрать неопубликованную карточку.")
            await interaction.followup.send("Розыгрыш не запущен. Подробности в журнале бота.", ephemeral=True)
            return
        try:
            await message.edit(view=EntryButtons(self.store))
        except discord.HTTPException:
            logging.exception("Не удалось добавить кнопки.")
            with self.store.db:
                self.store.db.execute("DELETE FROM giveaways WHERE message = ?", (message.id,))
            try:
                await message.delete()
            except discord.HTTPException:
                logging.exception("Не удалось убрать карточку без кнопок.")
            await interaction.followup.send("Discord не добавил кнопки. Попробуй запустить розыгрыш снова.", ephemeral=True)
            return
        await interaction.followup.send(f"Розыгрыш открыт! {message.jump_url}", ephemeral=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        token = os.environ["DISCORD_TOKEN"].strip()
        guild = int(os.environ["AVALON_SERVER_ID"])
        channel = int(os.environ["GIVEAWAY_CHANNEL_ID"])
        if not token or guild <= 0 or channel <= 0:
            raise ValueError
    except (KeyError, ValueError):
        raise SystemExit("Заполни DISCORD_TOKEN, AVALON_SERVER_ID и GIVEAWAY_CHANNEL_ID в файле .env.")
    Avalon(guild, channel, GiveawayStore(ROOT / "giveaways.sqlite3")).run(token)
