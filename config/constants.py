"""Static constants - colors, emojis. No IDs here (those are dashboard-configured)."""

# Embed colors
COLOR_SUCCESS = 0x57F287
COLOR_ERROR = 0xED4245
COLOR_WARNING = 0xFEE75C
COLOR_INFO = 0x5865F2
COLOR_DEFAULT = 0x2B2D31

# Emojis
EMOJI_SUCCESS = "✅"
EMOJI_ERROR = "❌"
EMOJI_WARNING = "⚠️"
EMOJI_TICKET = "🎫"
EMOJI_LOCK = "🔒"

# Server tax: the server charges the SENDER this % extra on every /pay (pay 100m -> 102m leaves the account).
# Every payout the owners make is reduced so the account that sends it loses exactly the intended amount.
TAX_PERCENT = 2
