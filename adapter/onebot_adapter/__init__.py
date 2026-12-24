"""OneBot V11 adapter gateway for AstrBot.

A thin, dependency-light process that sits between a QQ protocol backend
(NapCat / SnowLuma / any OneBot V11 implementation) and AstrBot's
`aiocqhttp` platform:

    protocol backend  --(reverse WS)-->  this gateway  --(reverse WS)-->  AstrBot

It keeps the AstrBot connection alive independently of the protocol backend,
buffers events across short backend outages, de-duplicates replayed events and
supervises the backend process/container (memory ceiling, restart cooldown).
"""

__version__ = "0.1.0"
