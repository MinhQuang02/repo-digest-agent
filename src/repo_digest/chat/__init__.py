"""The chat service (phase C, ADR 0014): members of a Telegram group @mention the bot
to ask about the repositories the group follows, and manage its subscriptions
with commands, while the worker keeps posting digests unchanged.

- ``service``: long polling, intake, per-group queues, answers and commands.
- ``updates``: which messages address the bot (everything else is dropped).
- ``scope``: the group's repositories, built by code from the Telegram update;
  every tool resolves repositories only inside it (ADR 0016).
- ``agent``, ``prompt``, ``tools``: the GLM agent, its cache-friendly prompt and
  its read-only tools.
- ``memory``: the group's memory, compaction and member profiles (ADR 0015).
- ``commands``: slash commands; writes go through the internal HTTP API.
- ``render``: the answer's markdown subset as Telegram HTML, links locked to the scope.
"""
