"""/configureaza-server: creează rolurile, categoriile și canalele din config/server.yaml.

Reguli de siguranță:
- nu șterge niciun canal și niciun mesaj;
- redenumește doar ce are nume vechi trecut în config (cheia `fost`);
- canalele existente sunt recunoscute după nume (și categorie);
- cu arhiveaza_vechi=True mută canalele care nu mai sunt în config într-o
  categorie de arhivă vizibilă doar staff-ului (categoriile rămase goale se șterg);
- cu simulare=True (implicit) doar arată ce ar face.
"""
from __future__ import annotations

import io

import discord
from discord import app_commands
from discord.ext import commands

from ..config import CategorySpec, ChannelSpec


def _color(hex_str: str | None) -> discord.Colour:
    if not hex_str:
        return discord.Colour.default()
    return discord.Colour(int(hex_str.lstrip("#"), 16))


def _norm(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


def _slug(text: str) -> str:
    out = "".join(ch if ch.isalnum() else "-" for ch in text.lower())
    return "-".join(p for p in out.split("-") if p)


class SetupServer(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # ------------------------------------------------------------------ roluri
    def _wanted_roles(self) -> list[dict]:
        cfg = self.bot.cfg
        roles = [{"name": cfg.staff_role, "color": cfg.staff_role_raw.get("culoare"), "hoist": cfg.staff_role_raw.get("separat", True), "old": []}]
        for r in cfg.extra_roles:
            if r["nume"] == "Membru" and not cfg.verification:
                continue
            roles.append({"name": r["nume"], "color": r.get("culoare"), "hoist": r.get("separat", False), "old": []})
        if cfg.member_role and all(r["name"] != cfg.member_role for r in roles):
            roles.append({"name": cfg.member_role, "color": None, "hoist": False, "old": []})
        for g in cfg.games:
            roles.append({"name": g.role, "color": g.color, "hoist": False, "old": g.old_role})
            if g.competitive_role:
                roles.append({"name": g.competitive_role, "color": None, "hoist": False, "old": g.old_competitive_role})
        return roles

    # ------------------------------------------------------------ permisiuni
    def _category_overwrites(self, guild: discord.Guild, spec: CategorySpec, roles: dict[str, discord.Role]):
        cfg = self.bot.cfg
        staff = roles.get(cfg.staff_role)
        ow: dict = {guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_threads=True)}
        if spec.access == "staff":
            ow[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
            if staff:
                ow[staff] = discord.PermissionOverwrite(view_channel=True)
        elif spec.access == "membri" and cfg.member_role:
            ow[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
            member = roles.get(cfg.member_role)
            if member:
                ow[member] = discord.PermissionOverwrite(view_channel=True)
            if staff:
                ow[staff] = discord.PermissionOverwrite(view_channel=True)
        elif spec.access == "game" and cfg.hide_games:
            ow[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
            game_role = roles.get(spec.game_role or "")
            if game_role:
                ow[game_role] = discord.PermissionOverwrite(view_channel=True)
            if staff:
                ow[staff] = discord.PermissionOverwrite(view_channel=True)
        return ow

    def _channel_overwrites(self, guild, category: discord.CategoryChannel, spec: ChannelSpec, roles):
        ow = {k: discord.PermissionOverwrite.from_pair(*v.pair()) for k, v in category.overwrites.items()}
        cfg = self.bot.cfg
        if spec.access in ("membri", "staff"):
            base = ow.get(guild.default_role, discord.PermissionOverwrite())
            base.update(view_channel=False)
            ow[guild.default_role] = base
            for role_name in ([cfg.member_role] if spec.access == "membri" else []) + [cfg.staff_role]:
                role = roles.get(role_name or "")
                if role:
                    r = ow.get(role, discord.PermissionOverwrite())
                    r.update(view_channel=True)
                    ow[role] = r
        if spec.readonly:
            base = ow.get(guild.default_role, discord.PermissionOverwrite())
            base.update(send_messages=False, create_public_threads=False, add_reactions=True)
            ow[guild.default_role] = base
            staff = roles.get(self.bot.cfg.staff_role)
            if staff:
                s = ow.get(staff, discord.PermissionOverwrite())
                s.update(send_messages=True)
                ow[staff] = s
            me = ow.get(guild.me, discord.PermissionOverwrite())
            me.update(send_messages=True, view_channel=True)
            ow[guild.me] = me
        return ow

    # ------------------------------------------------------------------ găsire
    @staticmethod
    def _find_category(guild: discord.Guild, name: str) -> discord.CategoryChannel | None:
        exact = discord.utils.get(guild.categories, name=name)
        if exact:
            return exact
        return next((c for c in guild.categories if _norm(c.name) == _norm(name)), None)

    @staticmethod
    def _find_old_channel(guild: discord.Guild, category, old_names: list[str]):
        """Canalul cu nume vechi: întâi în categoria lui, apoi oriunde pe server."""
        wanted = {_norm(n) for n in old_names}
        if not wanted:
            return None
        pool = list(category.channels) if category else []
        pool += [c for c in guild.channels if not isinstance(c, discord.CategoryChannel)]
        return next((c for c in pool if _norm(c.name) in wanted), None)

    @staticmethod
    def _find_channel(category: discord.CategoryChannel, name: str):
        return next((c for c in category.channels if c.name == name or _norm(c.name) == _norm(name)), None)

    def _find_elsewhere(self, guild: discord.Guild, name: str):
        """Un canal cu același nume aflat într-o categorie care NU e în config (ex. Text Channels).
        Numele generice (general, anunturi...) nu se caută, ca să nu confundăm canale din alte jocuri."""
        if _norm(name) in {"general", "deckbuildingstrategie", "schimburivanzari", "anunturicompetitive", "cautajucatori", "recomandari"}:
            return None
        known = {_norm(c.name) for c in self.bot.cfg.categories}
        for ch in guild.channels:
            if isinstance(ch, discord.CategoryChannel):
                continue
            if _norm(ch.name) == _norm(name) and (ch.category is None or _norm(ch.category.name) not in known):
                return ch
        return None

    # ---------------------------------------------------------------- comanda
    @app_commands.command(name="configureaza-server", description="Creează rolurile, categoriile și canalele lipsă din config (nu șterge mesaje).")
    @app_commands.describe(
        simulare="Doar arată ce s-ar face, fără să modifice serverul (implicit: da)",
        actualizeaza_permisiuni="Aplică permisiunile din config și pe categoriile/canalele care există deja",
        arhiveaza_vechi="Mută în arhivă (vizibilă doar Staff) canalele care nu mai sunt în config și înlocuiește canalele text care trebuie să fie forum",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def configure(self, interaction: discord.Interaction, simulare: bool = True,
                        actualizeaza_permisiuni: bool = False, arhiveaza_vechi: bool = False):
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        assert guild is not None
        self.bot.cfg.reload()
        cfg = self.bot.cfg
        report: list[str] = ["SIMULARE – nu s-a modificat nimic." if simulare else "Modificări aplicate:"]
        reason = f"/configureaza-server de {interaction.user}"

        # 1. Roluri (cele cu nume vechi în config se redenumesc)
        roles: dict[str, discord.Role] = {}
        for spec in self._wanted_roles():
            found = self.bot.find_role(guild, spec["name"])
            if found is not None:
                roles[spec["name"]] = found
                if found.name != spec["name"]:
                    report.append(f"= rolul `{found.name}` folosit pentru `{spec['name']}`")
                continue
            old = next((r for r in (self.bot.find_role(guild, n) for n in spec["old"]) if r is not None), None)
            if old is not None:
                report.append(f"~ redenumesc rolul `{old.name}` → `{spec['name']}`")
                roles[spec["name"]] = old
                if not simulare:
                    await old.edit(name=spec["name"], reason=reason)
                continue
            report.append(f"+ rol `{spec['name']}`")
            if not simulare:
                roles[spec["name"]] = await guild.create_role(
                    name=spec["name"], colour=_color(spec["color"]), hoist=bool(spec["hoist"]),
                    mentionable=True, reason=reason,
                )

        archive_state: dict = {"cat": None}

        async def archive(channel, new_name: str | None = None) -> None:
            """Mută canalul în categoria de arhivă (vizibilă doar staff-ului)."""
            if simulare:
                return
            if archive_state["cat"] is None:
                archive_state["cat"] = self._find_category(guild, cfg.archive_category)
            if archive_state["cat"] is None:
                staff = roles.get(cfg.staff_role)
                ow = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    guild.me: discord.PermissionOverwrite(view_channel=True, manage_channels=True),
                }
                if staff:
                    ow[staff] = discord.PermissionOverwrite(view_channel=True)
                archive_state["cat"] = await guild.create_category(cfg.archive_category, overwrites=ow, reason=reason)
            kwargs = {"category": archive_state["cat"], "sync_permissions": True, "reason": reason}
            if new_name:
                kwargs["name"] = new_name
            await channel.edit(**kwargs)

        # 2. Categorii și canale
        position = 0
        handled: set[int] = set()  # canalele care corespund cu config-ul
        for cat_spec in cfg.categories:
            category = self._find_category(guild, cat_spec.name)
            if category is None and cat_spec.old_names:
                old_cat = next((c for c in (self._find_category(guild, n) for n in cat_spec.old_names) if c), None)
                if old_cat is not None:
                    report.append(f"~ redenumesc categoria **{old_cat.name}** → **{cat_spec.name}**")
                    category = old_cat
                    if not simulare:
                        await old_cat.edit(name=cat_spec.name, reason=reason)
            cat_ow = self._category_overwrites(guild, cat_spec, roles)
            if category is None:
                report.append(f"+ categorie **{cat_spec.name}**")
                if not simulare:
                    category = await guild.create_category(cat_spec.name, overwrites=cat_ow, reason=reason)
            elif actualizeaza_permisiuni:
                report.append(f"~ permisiuni categorie **{category.name}**")
                if not simulare:
                    await category.edit(overwrites=cat_ow, reason=reason)

            if category is not None and not simulare:
                try:
                    if category.position != position:
                        await category.edit(position=position, reason=reason)
                except discord.HTTPException:
                    pass
            position += 1

            for ch_spec in cat_spec.channels:
                existing = self._find_channel(category, ch_spec.name) if category else None
                if existing is None and ch_spec.old_names:
                    old_ch = self._find_old_channel(guild, category, ch_spec.old_names)
                    if old_ch is not None:
                        report.append(f"~ redenumesc `#{old_ch.name}` → `#{ch_spec.name}` în {cat_spec.name}")
                        existing = old_ch
                        if not simulare and category is not None:
                            await old_ch.edit(name=ch_spec.name, category=category, reason=reason)

                if existing is not None:
                    handled.add(existing.id)
                    want_forum = ch_spec.type == "forum"
                    if want_forum and not isinstance(existing, discord.ForumChannel):
                        if arhiveaza_vechi:
                            old_name = f"{existing.name}-vechi"
                            report.append(
                                f"~ `#{existing.name}` din {cat_spec.name} e canal text: îl mut în arhivă ca "
                                f"`#{old_name}` și creez forumul `#{ch_spec.name}`"
                            )
                            await archive(existing, old_name)
                            existing = None  # se creează forumul mai jos
                        else:
                            report.append(
                                f"! `#{existing.name}` din {cat_spec.name} e canal text; în config e forum. "
                                "Rulează cu `arhiveaza_vechi: True` ca să fie înlocuit cu forum."
                            )
                    if existing is not None:
                        if isinstance(existing, discord.ForumChannel) and not simulare:
                            await self._ensure_forum_tags(existing, report)
                        if actualizeaza_permisiuni and category is not None:
                            report.append(f"~ permisiuni `#{existing.name}`")
                            if not simulare:
                                await existing.edit(overwrites=self._channel_overwrites(guild, category, ch_spec, roles), reason=reason)
                        continue
                else:
                    elsewhere = self._find_elsewhere(guild, ch_spec.name)
                    if elsewhere is not None:
                        handled.add(elsewhere.id)
                        where = elsewhere.category.name if elsewhere.category else "fără categorie"
                        report.append(
                            f"! `#{elsewhere.name}` există deja în **{where}**. Nu creez duplicat; "
                            f"mută-l manual în {cat_spec.name} dacă vrei."
                        )
                        continue
                report.append(f"+ {ch_spec.type} `{ch_spec.name}` în {cat_spec.name}")
                if simulare or category is None:
                    continue
                ow = self._channel_overwrites(guild, category, ch_spec, roles)
                if ch_spec.type == "voce":
                    created = await guild.create_voice_channel(ch_spec.name, category=category, overwrites=ow, reason=reason)
                elif ch_spec.type == "forum":
                    try:
                        created = await guild.create_forum(
                            ch_spec.name, category=category, overwrites=ow, topic=ch_spec.topic, reason=reason,
                        )
                        await self._ensure_forum_tags(created, report)
                    except discord.HTTPException:
                        # Forumurile cer "Community" activat pe server; altfel facem canal text.
                        report.append(f"! `{ch_spec.name}` creat ca text (forumurile cer Community activat pe server)")
                        created = await guild.create_text_channel(ch_spec.name, category=category, overwrites=ow, topic=ch_spec.topic, reason=reason)
                else:
                    created = await guild.create_text_channel(ch_spec.name, category=category, overwrites=ow, topic=ch_spec.topic, reason=reason)
                handled.add(created.id)

        # 3. Ce există pe server dar nu e în config
        known = {_norm(c.name) for c in cfg.categories} | {_norm(n) for c in cfg.categories for n in c.old_names}
        archive_norm = _norm(cfg.archive_category)
        if arhiveaza_vechi:
            report.append("")
            report.append(f"Arhivă (**{cfg.archive_category}**, vizibilă doar Staff):")
            # canalele de sistem cerute de Discord (reguli, actualizări Community etc.) nu se mută
            system_ids = {c.id for c in (guild.rules_channel, guild.public_updates_channel, guild.system_channel,
                                         guild.safety_alerts_channel, guild.afk_channel) if c is not None}
            to_archive = []
            for ch in guild.channels:
                if isinstance(ch, discord.CategoryChannel) or ch.id in handled:
                    continue
                if ch.id in system_ids:
                    report.append(f"! `#{ch.name}` e canal de sistem Discord (setări server), nu îl mut")
                    continue
                if ch.category is not None and _norm(ch.category.name) == archive_norm:
                    continue
                to_archive.append(ch)
            for ch in sorted(to_archive, key=lambda c: (c.category.position if c.category else -1, c.position)):
                prefix = _slug(ch.category.name.split("|")[-1]) if ch.category else "fara-categorie"
                new_name = ch.name if _norm(ch.name).startswith(_norm(prefix)) else f"{prefix}-{ch.name}"
                if isinstance(ch, discord.VoiceChannel):
                    new_name = f"{ch.category.name.split('|')[-1].strip()} {ch.name}" if ch.category else ch.name
                where = ch.category.name if ch.category else "fără categorie"
                report.append(f"→ `#{ch.name}` din {where} → `#{new_name}`")
                await archive(ch, new_name if new_name != ch.name else None)
            # categoriile rămase goale (în afara celor din config) se șterg
            for cat in guild.categories:
                if _norm(cat.name) in known or _norm(cat.name) == archive_norm:
                    continue
                moved = {c.id for c in to_archive}
                remaining = [c for c in cat.channels if c.id not in moved]
                if not remaining:
                    report.append(f"- categoria goală **{cat.name}** se șterge")
                    if not simulare:
                        await cat.delete(reason=reason)
            if not to_archive:
                report.append("nimic de arhivat")
            if archive_state["cat"] is not None and not simulare:
                try:
                    await archive_state["cat"].edit(position=len(guild.categories), reason=reason)
                except discord.HTTPException:
                    pass
        else:
            extra = [c.name for c in guild.categories if _norm(c.name) not in known and _norm(c.name) != archive_norm]
            if extra:
                report.append("")
                report.append("Categorii care nu sunt în config (nu le-am atins): " + ", ".join(f"**{n}**" for n in extra))
            orphans = [c.name for c in guild.channels if c.category is None and not isinstance(c, discord.CategoryChannel)]
            if orphans:
                report.append("Canale fără categorie: " + ", ".join(f"`{n}`" for n in orphans))
            if extra or orphans:
                report.append("Rulează cu `arhiveaza_vechi: True` ca să le muți în arhivă.")

        if len(report) == 1:
            report.append("Totul este deja la zi. ✅")
        if simulare and len(report) > 1:
            report.append("\nDacă arată bine, rulează din nou cu `simulare: False`.")
        await self._send_report(interaction, "\n".join(report))

    async def _ensure_forum_tags(self, forum: discord.ForumChannel, report: list[str]) -> None:
        names = {t.name for t in forum.available_tags}
        missing = [t for t in self.bot.cfg.forum_tags if t not in names]
        if not missing:
            return
        tags = list(forum.available_tags) + [discord.ForumTag(name=t) for t in missing]
        await forum.edit(available_tags=tags[:20])
        report.append(f"+ etichete în `#{forum.name}`: {', '.join(missing)}")

    @staticmethod
    async def _send_report(interaction: discord.Interaction, text: str) -> None:
        if len(text) <= 1900:
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.followup.send(
                "Raportul e lung, l-am pus în fișier.",
                file=discord.File(io.BytesIO(text.encode()), filename="raport-configurare.txt"),
                ephemeral=True,
            )


async def setup(bot):
    await bot.add_cog(SetupServer(bot))
