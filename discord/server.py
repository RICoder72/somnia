"""
Somnia Discord MCP -- server administration via the Discord REST API.

Thin, stateless wrapper over https://discord.com/api/v10 using the Somnia
bot token. No gateway connection: this is an admin tool, not a chat bot.

Env:
  SOMNIA_DISCORD_TOKEN   bot token (required)
  SOMNIA_DISCORD_GUILD   default guild id used when guild_id is omitted

Tools are grouped: guild, channels, roles, members, messages, moderation,
audit, invites, plus `raw_request` as the escape hatch for anything the
typed tools do not cover.
"""

import functools
import json
import os
import time
from typing import Any, Optional
from urllib.parse import quote

import httpx
from fastmcp import FastMCP

API = "https://discord.com/api/v10"
TOKEN = os.environ.get("SOMNIA_DISCORD_TOKEN", "")
DEFAULT_GUILD = os.environ.get("SOMNIA_DISCORD_GUILD", "")

mcp = FastMCP("Somnia Discord")

CHANNEL_TYPES = {
    "text": 0, "voice": 2, "category": 4, "announcement": 5,
    "stage": 13, "forum": 15, "media": 16,
}
CHANNEL_TYPE_NAMES = {v: k for k, v in CHANNEL_TYPES.items()}
CHANNEL_TYPE_NAMES.update({10: "news_thread", 11: "public_thread", 12: "private_thread"})

# ---------------------------------------------------------------- helpers

def _client() -> httpx.Client:
    return httpx.Client(
        base_url=API,
        headers={
            "Authorization": f"Bot {TOKEN}",
            "User-Agent": "SomniaDiscordMCP (https://github.com/somnia, 0.1)",
        },
        timeout=30,
    )


def _req(method: str, path: str, body: Any = None, params: dict | None = None,
         reason: str | None = None) -> Any:
    """Call the API, honouring rate limits once, returning parsed JSON or {}."""
    if not TOKEN:
        raise RuntimeError("SOMNIA_DISCORD_TOKEN is not set")
    # httpx treats an absolute URL as overriding base_url, which would send the
    # bot token to whatever host the (LLM) caller named (REVIEW.md M-16).
    _route = path.split("?", 1)[0] if isinstance(path, str) else ""
    if not _route.startswith("/") or "://" in _route or _route.startswith("//"):
        raise ValueError(f"path must be relative to the Discord API, e.g. /guilds/<id>: {path!r}")
    headers = {}
    if reason:
        # Discord expects this header URL-encoded; raw non-ASCII breaks httpx.
        headers["X-Audit-Log-Reason"] = quote(reason[:512], safe=" ")
    with _client() as c:
        for attempt in range(3):
            r = c.request(method, path, json=body, params=params, headers=headers)
            if r.status_code == 429:
                wait = float(r.headers.get("Retry-After", "1"))
                time.sleep(min(wait, 10))
                continue
            break
    if r.status_code >= 400:
        try:
            detail = r.json()
        except Exception:
            detail = r.text
        raise RuntimeError(f"Discord {r.status_code} on {method} {path}: {json.dumps(detail)[:800]}")
    if r.status_code == 204 or not r.content:
        return {}
    return r.json()


def _guild(guild_id: str | None) -> str:
    g = guild_id or DEFAULT_GUILD
    if not g:
        raise RuntimeError("guild_id required (no SOMNIA_DISCORD_GUILD default set)")
    return g


def _fmt(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False)


def _wrap(fn):
    """Turn exceptions into readable tool output instead of MCP errors."""
    @functools.wraps(fn)
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:
            return f"[error] {e}"
    return inner

# ---------------------------------------------------------------- guild

@mcp.tool()
@_wrap
def ping() -> str:
    """Health check: confirms the token works and shows the bot identity."""
    me = _req("GET", "/users/@me")
    guilds = _req("GET", "/users/@me/guilds")
    names = ", ".join(f"{g['name']} ({g['id']})" for g in guilds) or "(none)"
    return f"pong from Somnia Discord -- bot {me['username']}#{me.get('discriminator','0')} ({me['id']}); guilds: {names}"


@mcp.tool()
@_wrap
def guild_info(guild_id: str = "") -> str:
    """Guild summary: name, owner, counts, features, system channels."""
    g = _req("GET", f"/guilds/{_guild(guild_id)}", params={"with_counts": "true"})
    keep = ["id", "name", "owner_id", "approximate_member_count", "approximate_presence_count",
            "verification_level", "default_message_notifications", "explicit_content_filter",
            "system_channel_id", "rules_channel_id", "public_updates_channel_id",
            "afk_channel_id", "afk_timeout", "premium_tier", "features", "description"]
    return _fmt({k: g.get(k) for k in keep})


@mcp.tool()
@_wrap
def guild_update(guild_id: str = "", name: str = "", description: str = "",
                 system_channel_id: str = "", rules_channel_id: str = "",
                 afk_channel_id: str = "", afk_timeout: int = 0,
                 verification_level: int = -1, reason: str = "") -> str:
    """Update guild settings. Only non-empty / non-default args are sent."""
    body: dict = {}
    if name: body["name"] = name
    if description: body["description"] = description
    if system_channel_id: body["system_channel_id"] = system_channel_id
    if rules_channel_id: body["rules_channel_id"] = rules_channel_id
    if afk_channel_id: body["afk_channel_id"] = afk_channel_id
    if afk_timeout: body["afk_timeout"] = afk_timeout
    if verification_level >= 0: body["verification_level"] = verification_level
    if not body:
        return "[nothing to update]"
    return _fmt(_req("PATCH", f"/guilds/{_guild(guild_id)}", body, reason=reason or None))

# ---------------------------------------------------------------- channels

@mcp.tool()
@_wrap
def channel_list(guild_id: str = "") -> str:
    """List channels grouped under their categories, with ids, types and positions."""
    chans = _req("GET", f"/guilds/{_guild(guild_id)}/channels")
    cats = {c["id"]: c for c in chans if c["type"] == 4}
    by_parent: dict = {}
    for c in chans:
        if c["type"] == 4:
            continue
        by_parent.setdefault(c.get("parent_id"), []).append(c)
    lines = []

    def line(c):
        t = CHANNEL_TYPE_NAMES.get(c["type"], str(c["type"]))
        extra = f"  topic: {c['topic']}" if c.get("topic") else ""
        return f"  [{t}] #{c['name']}  id={c['id']}  pos={c.get('position')}{extra}"

    for c in sorted(by_parent.get(None, []), key=lambda x: x.get("position", 0)):
        lines.append(line(c))
    for cat in sorted(cats.values(), key=lambda x: x.get("position", 0)):
        lines.append(f"[category] {cat['name']}  id={cat['id']}  pos={cat.get('position')}")
        for c in sorted(by_parent.get(cat["id"], []), key=lambda x: x.get("position", 0)):
            lines.append(line(c))
    return "\n".join(lines) or "(no channels)"


@mcp.tool()
@_wrap
def channel_get(channel_id: str) -> str:
    """Full channel object including permission overwrites."""
    return _fmt(_req("GET", f"/channels/{channel_id}"))


@mcp.tool()
@_wrap
def channel_create(name: str, type: str = "text", guild_id: str = "", parent_id: str = "",
                   topic: str = "", position: int = -1, nsfw: bool = False,
                   slowmode_seconds: int = 0, reason: str = "") -> str:
    """
    Create a channel. type: text|voice|category|announcement|stage|forum|media.
    parent_id places it under a category.
    """
    if type not in CHANNEL_TYPES:
        return f"[error] unknown type {type!r}; use one of {list(CHANNEL_TYPES)}"
    body: dict = {"name": name, "type": CHANNEL_TYPES[type]}
    if parent_id: body["parent_id"] = parent_id
    if topic: body["topic"] = topic
    if position >= 0: body["position"] = position
    if nsfw: body["nsfw"] = True
    if slowmode_seconds: body["rate_limit_per_user"] = slowmode_seconds
    c = _req("POST", f"/guilds/{_guild(guild_id)}/channels", body, reason=reason or None)
    return f"created #{c['name']} id={c['id']} type={CHANNEL_TYPE_NAMES.get(c['type'])}"


@mcp.tool()
@_wrap
def channel_update(channel_id: str, name: str = "", topic: str = "", parent_id: str = "",
                   position: int = -1, nsfw: Optional[bool] = None,
                   slowmode_seconds: int = -1, archived: Optional[bool] = None,
                   locked: Optional[bool] = None, reason: str = "") -> str:
    """Rename / retopic / move a channel. Use parent_id="none" to detach from category. archived/locked apply to threads."""
    body: dict = {}
    if name: body["name"] = name
    if topic: body["topic"] = topic
    if parent_id: body["parent_id"] = None if parent_id == "none" else parent_id
    if position >= 0: body["position"] = position
    if nsfw is not None: body["nsfw"] = nsfw
    if slowmode_seconds >= 0: body["rate_limit_per_user"] = slowmode_seconds
    if archived is not None: body["archived"] = archived
    if locked is not None: body["locked"] = locked
    if not body:
        return "[nothing to update]"
    c = _req("PATCH", f"/channels/{channel_id}", body, reason=reason or None)
    return f"updated #{c.get('name')} id={c['id']}"


@mcp.tool()
@_wrap
def channel_delete(channel_id: str, reason: str = "") -> str:
    """Delete a channel or thread. Irreversible."""
    c = _req("DELETE", f"/channels/{channel_id}", reason=reason or None)
    return f"deleted #{c.get('name')} id={channel_id}"


@mcp.tool()
@_wrap
def channel_reorder(guild_id: str = "", order: str = "") -> str:
    """
    Reorder channels. order is JSON: [{"id": "...", "position": 0, "parent_id": "..."}, ...]
    parent_id is optional per item. Positions are relative within the parent.
    """
    items = json.loads(order)
    _req("PATCH", f"/guilds/{_guild(guild_id)}/channels", items)
    return f"reordered {len(items)} channels"


@mcp.tool()
@_wrap
def channel_permission_set(channel_id: str, target_id: str, target_type: str = "role",
                           allow: str = "0", deny: str = "0", reason: str = "") -> str:
    """
    Set a permission overwrite on a channel. target_type: role|member.
    allow/deny are permission bitfield strings (see permission_bits).
    """
    t = {"role": 0, "member": 1}[target_type]
    _req("PUT", f"/channels/{channel_id}/permissions/{target_id}",
         {"type": t, "allow": str(allow), "deny": str(deny)}, reason=reason or None)
    return f"overwrite set on {channel_id} for {target_type} {target_id}: allow={allow} deny={deny}"


@mcp.tool()
@_wrap
def channel_permission_delete(channel_id: str, target_id: str, reason: str = "") -> str:
    """Remove a permission overwrite from a channel."""
    _req("DELETE", f"/channels/{channel_id}/permissions/{target_id}", reason=reason or None)
    return f"overwrite removed on {channel_id} for {target_id}"


@mcp.tool()
@_wrap
def channel_sync_permissions(channel_id: str, reason: str = "") -> str:
    """Sync a channel's overwrites to its parent category."""
    c = _req("GET", f"/channels/{channel_id}")
    parent = c.get("parent_id")
    if not parent:
        return "[error] channel has no parent category"
    p = _req("GET", f"/channels/{parent}")
    _req("PATCH", f"/channels/{channel_id}",
         {"permission_overwrites": p.get("permission_overwrites", [])}, reason=reason or None)
    return f"synced #{c['name']} to category {p['name']}"


@mcp.tool()
@_wrap
def permission_bits() -> str:
    """Reference table of permission names -> bit values, for allow/deny fields."""
    bits = {
        "CREATE_INSTANT_INVITE": 1 << 0, "KICK_MEMBERS": 1 << 1, "BAN_MEMBERS": 1 << 2,
        "ADMINISTRATOR": 1 << 3, "MANAGE_CHANNELS": 1 << 4, "MANAGE_GUILD": 1 << 5,
        "ADD_REACTIONS": 1 << 6, "VIEW_AUDIT_LOG": 1 << 7, "PRIORITY_SPEAKER": 1 << 8,
        "STREAM": 1 << 9, "VIEW_CHANNEL": 1 << 10, "SEND_MESSAGES": 1 << 11,
        "SEND_TTS_MESSAGES": 1 << 12, "MANAGE_MESSAGES": 1 << 13, "EMBED_LINKS": 1 << 14,
        "ATTACH_FILES": 1 << 15, "READ_MESSAGE_HISTORY": 1 << 16, "MENTION_EVERYONE": 1 << 17,
        "USE_EXTERNAL_EMOJIS": 1 << 18, "VIEW_GUILD_INSIGHTS": 1 << 19, "CONNECT": 1 << 20,
        "SPEAK": 1 << 21, "MUTE_MEMBERS": 1 << 22, "DEAFEN_MEMBERS": 1 << 23,
        "MOVE_MEMBERS": 1 << 24, "USE_VAD": 1 << 25, "CHANGE_NICKNAME": 1 << 26,
        "MANAGE_NICKNAMES": 1 << 27, "MANAGE_ROLES": 1 << 28, "MANAGE_WEBHOOKS": 1 << 29,
        "MANAGE_GUILD_EXPRESSIONS": 1 << 30, "USE_APPLICATION_COMMANDS": 1 << 31,
        "REQUEST_TO_SPEAK": 1 << 32, "MANAGE_EVENTS": 1 << 33, "MANAGE_THREADS": 1 << 34,
        "CREATE_PUBLIC_THREADS": 1 << 35, "CREATE_PRIVATE_THREADS": 1 << 36,
        "USE_EXTERNAL_STICKERS": 1 << 37, "SEND_MESSAGES_IN_THREADS": 1 << 38,
        "USE_EMBEDDED_ACTIVITIES": 1 << 39, "MODERATE_MEMBERS": 1 << 40,
        "VIEW_CREATOR_MONETIZATION_ANALYTICS": 1 << 41, "USE_SOUNDBOARD": 1 << 42,
        "CREATE_GUILD_EXPRESSIONS": 1 << 43, "CREATE_EVENTS": 1 << 44,
        "USE_EXTERNAL_SOUNDS": 1 << 45, "SEND_VOICE_MESSAGES": 1 << 46,
        "SEND_POLLS": 1 << 49, "USE_EXTERNAL_APPS": 1 << 50, "PIN_MESSAGES": 1 << 51,
    }
    return "\n".join(f"{k:40} {v}" for k, v in bits.items())


@mcp.tool()
@_wrap
def permission_decode(bitfield: str) -> str:
    """Decode a permission bitfield string into permission names."""
    table = {int(line.split()[1]): line.split()[0] for line in permission_bits().splitlines()}
    v = int(bitfield)
    names = [name for bit, name in sorted(table.items()) if v & bit]
    return ", ".join(names) or "(none)"

# ---------------------------------------------------------------- roles

@mcp.tool()
@_wrap
def role_list(guild_id: str = "") -> str:
    """List roles, highest position first, with ids, colors, hoist/mentionable, and permissions."""
    roles = _req("GET", f"/guilds/{_guild(guild_id)}/roles")
    lines = []
    for r in sorted(roles, key=lambda x: -x["position"]):
        flags = []
        if r.get("hoist"): flags.append("hoist")
        if r.get("mentionable"): flags.append("mentionable")
        if r.get("managed"): flags.append("managed")
        lines.append(f"pos={r['position']:>2}  {r['name']:30} id={r['id']}  color=#{r['color']:06x}  "
                     f"perms={r['permissions']}  {' '.join(flags)}")
    return "\n".join(lines)


@mcp.tool()
@_wrap
def role_create(name: str, guild_id: str = "", permissions: str = "0", color: str = "",
                hoist: bool = False, mentionable: bool = False, reason: str = "") -> str:
    """Create a role. color as hex like 'ff8800'. permissions is a bitfield string."""
    body: dict = {"name": name, "permissions": str(permissions), "hoist": hoist, "mentionable": mentionable}
    if color: body["color"] = int(color.lstrip("#"), 16)
    r = _req("POST", f"/guilds/{_guild(guild_id)}/roles", body, reason=reason or None)
    return f"created role {r['name']} id={r['id']}"


@mcp.tool()
@_wrap
def role_update(role_id: str, guild_id: str = "", name: str = "", permissions: str = "",
                color: str = "", hoist: Optional[bool] = None, mentionable: Optional[bool] = None,
                reason: str = "") -> str:
    """Update a role's name/permissions/color/flags."""
    body: dict = {}
    if name: body["name"] = name
    if permissions: body["permissions"] = str(permissions)
    if color: body["color"] = int(color.lstrip("#"), 16)
    if hoist is not None: body["hoist"] = hoist
    if mentionable is not None: body["mentionable"] = mentionable
    if not body:
        return "[nothing to update]"
    r = _req("PATCH", f"/guilds/{_guild(guild_id)}/roles/{role_id}", body, reason=reason or None)
    return f"updated role {r['name']} id={r['id']}"


@mcp.tool()
@_wrap
def role_delete(role_id: str, guild_id: str = "", reason: str = "") -> str:
    """Delete a role."""
    _req("DELETE", f"/guilds/{_guild(guild_id)}/roles/{role_id}", reason=reason or None)
    return f"deleted role {role_id}"


@mcp.tool()
@_wrap
def role_reorder(guild_id: str = "", order: str = "") -> str:
    """Reorder roles. order is JSON: [{"id": "...", "position": 5}, ...]. Bot cannot move roles above its own."""
    items = json.loads(order)
    _req("PATCH", f"/guilds/{_guild(guild_id)}/roles", items)
    return f"reordered {len(items)} roles"

# ---------------------------------------------------------------- members

@mcp.tool()
@_wrap
def member_list(guild_id: str = "", limit: int = 100, after: str = "0") -> str:
    """List members (up to 1000 per call). Shows username, nick, roles, join date."""
    ms = _req("GET", f"/guilds/{_guild(guild_id)}/members",
              params={"limit": min(max(limit, 1), 1000), "after": after})
    lines = []
    for m in ms:
        u = m["user"]
        bot = " [bot]" if u.get("bot") else ""
        nick = f" ({m['nick']})" if m.get("nick") else ""
        lines.append(f"{u['username']}{nick}{bot}  id={u['id']}  joined={m.get('joined_at','')[:10]}  roles={m.get('roles')}")
    return "\n".join(lines) or "(no members)"


@mcp.tool()
@_wrap
def member_search(query: str, guild_id: str = "", limit: int = 20) -> str:
    """Search members by username/nick prefix."""
    ms = _req("GET", f"/guilds/{_guild(guild_id)}/members/search", params={"query": query, "limit": limit})
    return "\n".join(f"{m['user']['username']}  id={m['user']['id']}  roles={m.get('roles')}" for m in ms) or "(no match)"


@mcp.tool()
@_wrap
def member_get(user_id: str, guild_id: str = "") -> str:
    """Full member object."""
    return _fmt(_req("GET", f"/guilds/{_guild(guild_id)}/members/{user_id}"))


@mcp.tool()
@_wrap
def member_role_add(user_id: str, role_id: str, guild_id: str = "", reason: str = "") -> str:
    """Give a member a role."""
    _req("PUT", f"/guilds/{_guild(guild_id)}/members/{user_id}/roles/{role_id}", reason=reason or None)
    return f"added role {role_id} to {user_id}"


@mcp.tool()
@_wrap
def member_role_remove(user_id: str, role_id: str, guild_id: str = "", reason: str = "") -> str:
    """Remove a role from a member."""
    _req("DELETE", f"/guilds/{_guild(guild_id)}/members/{user_id}/roles/{role_id}", reason=reason or None)
    return f"removed role {role_id} from {user_id}"


@mcp.tool()
@_wrap
def member_nick(user_id: str, nick: str, guild_id: str = "", reason: str = "") -> str:
    """Set a member's nickname (empty string clears it)."""
    _req("PATCH", f"/guilds/{_guild(guild_id)}/members/{user_id}", {"nick": nick or None}, reason=reason or None)
    return f"nick for {user_id} -> {nick or '(cleared)'}"

# ---------------------------------------------------------------- messages

@mcp.tool()
@_wrap
def message_list(channel_id: str, limit: int = 25, before: str = "", after: str = "") -> str:
    """Read recent messages in a channel (newest first). before/after take message ids."""
    params: dict = {"limit": min(max(limit, 1), 100)}
    if before: params["before"] = before
    if after: params["after"] = after
    msgs = _req("GET", f"/channels/{channel_id}/messages", params=params)
    lines = []
    for m in msgs:
        pin = " [pinned]" if m.get("pinned") else ""
        att = f" [+{len(m['attachments'])} attachments]" if m.get("attachments") else ""
        emb = f" [+{len(m['embeds'])} embeds]" if m.get("embeds") else ""
        lines.append(f"{m['timestamp'][:16]}  {m['author']['username']}  id={m['id']}{pin}{att}{emb}\n    {m.get('content','')}")
    return "\n".join(lines) or "(no messages)"


@mcp.tool()
@_wrap
def message_get(channel_id: str, message_id: str) -> str:
    """Full message object (embeds, attachments, reactions)."""
    return _fmt(_req("GET", f"/channels/{channel_id}/messages/{message_id}"))


@mcp.tool()
@_wrap
def message_send(channel_id: str, content: str = "", embed_json: str = "",
                 reply_to: str = "", suppress_mentions: bool = True) -> str:
    """
    Post a message as the bot. embed_json is an optional Discord embed object
    (title, description, color, fields...). Mentions are suppressed by default.
    """
    body: dict = {}
    if content: body["content"] = content
    if embed_json: body["embeds"] = [json.loads(embed_json)]
    if reply_to: body["message_reference"] = {"message_id": reply_to}
    if suppress_mentions: body["allowed_mentions"] = {"parse": []}
    if not body.get("content") and not body.get("embeds"):
        return "[error] content or embed_json required"
    m = _req("POST", f"/channels/{channel_id}/messages", body)
    return f"sent message id={m['id']} in {channel_id}"


@mcp.tool()
@_wrap
def message_edit(channel_id: str, message_id: str, content: str = "", embed_json: str = "") -> str:
    """Edit a message the bot sent."""
    body: dict = {}
    if content: body["content"] = content
    if embed_json: body["embeds"] = [json.loads(embed_json)]
    _req("PATCH", f"/channels/{channel_id}/messages/{message_id}", body)
    return f"edited {message_id}"


@mcp.tool()
@_wrap
def message_delete(channel_id: str, message_id: str, reason: str = "") -> str:
    """Delete a message."""
    _req("DELETE", f"/channels/{channel_id}/messages/{message_id}", reason=reason or None)
    return f"deleted {message_id}"


@mcp.tool()
@_wrap
def message_bulk_delete(channel_id: str, message_ids: str, reason: str = "") -> str:
    """Delete 2-100 messages (<14 days old). message_ids is a JSON array or comma list."""
    ids = json.loads(message_ids) if message_ids.strip().startswith("[") else [s.strip() for s in message_ids.split(",")]
    _req("POST", f"/channels/{channel_id}/messages/bulk-delete", {"messages": ids}, reason=reason or None)
    return f"bulk deleted {len(ids)} messages"


@mcp.tool()
@_wrap
def message_pin(channel_id: str, message_id: str, reason: str = "") -> str:
    """Pin a message."""
    _req("PUT", f"/channels/{channel_id}/pins/{message_id}", reason=reason or None)
    return f"pinned {message_id}"


@mcp.tool()
@_wrap
def message_unpin(channel_id: str, message_id: str, reason: str = "") -> str:
    """Unpin a message."""
    _req("DELETE", f"/channels/{channel_id}/pins/{message_id}", reason=reason or None)
    return f"unpinned {message_id}"


@mcp.tool()
@_wrap
def pins_list(channel_id: str) -> str:
    """List pinned messages in a channel."""
    res = _req("GET", f"/channels/{channel_id}/pins")
    items = res.get("items", res) if isinstance(res, dict) else res
    out = []
    for it in items:
        m = it.get("message", it)
        out.append(f"{m['id']}  {m['author']['username']}: {m.get('content','')[:200]}")
    return "\n".join(out) or "(no pins)"


@mcp.tool()
@_wrap
def thread_create(channel_id: str, name: str, message_id: str = "", private: bool = False,
                  auto_archive_minutes: int = 1440, reason: str = "") -> str:
    """Create a thread, optionally from an existing message."""
    body: dict = {"name": name, "auto_archive_duration": auto_archive_minutes}
    if message_id:
        t = _req("POST", f"/channels/{channel_id}/messages/{message_id}/threads", body, reason=reason or None)
    else:
        body["type"] = 12 if private else 11
        t = _req("POST", f"/channels/{channel_id}/threads", body, reason=reason or None)
    return f"created thread {t['name']} id={t['id']}"


@mcp.tool()
@_wrap
def webhook_list(guild_id: str = "") -> str:
    """List webhooks in the guild."""
    hs = _req("GET", f"/guilds/{_guild(guild_id)}/webhooks")
    return "\n".join(f"{h['name']}  id={h['id']}  channel={h['channel_id']}  type={h['type']}" for h in hs) or "(none)"

# ---------------------------------------------------------------- moderation

@mcp.tool()
@_wrap
def member_kick(user_id: str, guild_id: str = "", reason: str = "") -> str:
    """Kick a member."""
    _req("DELETE", f"/guilds/{_guild(guild_id)}/members/{user_id}", reason=reason or None)
    return f"kicked {user_id}"


@mcp.tool()
@_wrap
def member_ban(user_id: str, guild_id: str = "", delete_message_seconds: int = 0, reason: str = "") -> str:
    """Ban a user. delete_message_seconds purges their recent messages (max 604800)."""
    _req("PUT", f"/guilds/{_guild(guild_id)}/bans/{user_id}",
         {"delete_message_seconds": min(delete_message_seconds, 604800)}, reason=reason or None)
    return f"banned {user_id}"


@mcp.tool()
@_wrap
def member_unban(user_id: str, guild_id: str = "", reason: str = "") -> str:
    """Remove a ban."""
    _req("DELETE", f"/guilds/{_guild(guild_id)}/bans/{user_id}", reason=reason or None)
    return f"unbanned {user_id}"


@mcp.tool()
@_wrap
def ban_list(guild_id: str = "") -> str:
    """List bans."""
    bs = _req("GET", f"/guilds/{_guild(guild_id)}/bans")
    return "\n".join(f"{b['user']['username']}  id={b['user']['id']}  reason={b.get('reason')}" for b in bs) or "(no bans)"


@mcp.tool()
@_wrap
def member_timeout(user_id: str, minutes: int, guild_id: str = "", reason: str = "") -> str:
    """Time out a member for N minutes (0 clears). Max 28 days."""
    if minutes <= 0:
        until = None
    else:
        from datetime import datetime, timedelta, timezone
        until = (datetime.now(timezone.utc) + timedelta(minutes=min(minutes, 40320))).isoformat()
    _req("PATCH", f"/guilds/{_guild(guild_id)}/members/{user_id}",
         {"communication_disabled_until": until}, reason=reason or None)
    return f"timeout for {user_id}: {'cleared' if until is None else until}"

# ---------------------------------------------------------------- audit / invites

@mcp.tool()
@_wrap
def audit_log(guild_id: str = "", limit: int = 25, action_type: int = 0, user_id: str = "") -> str:
    """
    Recent audit log entries. action_type filters (e.g. 10 channel create, 12 channel delete,
    20 kick, 22 ban, 30 role create, 73 message delete). 0 = all.
    """
    params: dict = {"limit": min(max(limit, 1), 100)}
    if action_type: params["action_type"] = action_type
    if user_id: params["user_id"] = user_id
    log = _req("GET", f"/guilds/{_guild(guild_id)}/audit-logs", params=params)
    users = {u["id"]: u["username"] for u in log.get("users", [])}
    lines = []
    for e in log.get("audit_log_entries", []):
        who = users.get(e.get("user_id"), e.get("user_id"))
        changes = "; ".join(f"{c.get('key')}: {c.get('old_value')} -> {c.get('new_value')}" for c in e.get("changes", []))
        r = f"  reason: {e['reason']}" if e.get("reason") else ""
        lines.append(f"[{e['action_type']}] by {who} on {e.get('target_id')}  {changes}{r}")
    return "\n".join(lines) or "(empty)"


@mcp.tool()
@_wrap
def invite_list(guild_id: str = "") -> str:
    """List active invites."""
    invs = _req("GET", f"/guilds/{_guild(guild_id)}/invites")
    return "\n".join(f"{i['code']}  channel={i['channel']['name']}  uses={i.get('uses')}/{i.get('max_uses') or 'inf'}  "
                     f"by={i.get('inviter',{}).get('username')}  expires={i.get('expires_at')}" for i in invs) or "(none)"


@mcp.tool()
@_wrap
def invite_create(channel_id: str, max_age_seconds: int = 86400, max_uses: int = 0,
                  temporary: bool = False, unique: bool = True, reason: str = "") -> str:
    """Create an invite to a channel. max_age 0 = never expires, max_uses 0 = unlimited."""
    i = _req("POST", f"/channels/{channel_id}/invites",
             {"max_age": max_age_seconds, "max_uses": max_uses, "temporary": temporary, "unique": unique},
             reason=reason or None)
    return f"https://discord.gg/{i['code']}"


@mcp.tool()
@_wrap
def invite_delete(code: str, reason: str = "") -> str:
    """Revoke an invite."""
    _req("DELETE", f"/invites/{code}", reason=reason or None)
    return f"revoked {code}"

# ---------------------------------------------------------------- escape hatch

@mcp.tool()
@_wrap
def raw_request(method: str, path: str, body_json: str = "", params_json: str = "", reason: str = "") -> str:
    """
    Call any Discord REST endpoint directly. path is relative to /api/v10,
    e.g. "/guilds/123/emojis". body_json/params_json are JSON strings.
    Use when a typed tool does not cover what you need.
    """
    body = json.loads(body_json) if body_json else None
    params = json.loads(params_json) if params_json else None
    return _fmt(_req(method.upper(), path, body, params, reason=reason or None))


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=8004, path="/discord")
