"""Optional AI assistant (OpenRouter). ADVICE ONLY.

Hard guarantees of this package:
  * It never places trades and has no access to the risk rules, overrides or positions: it receives a small,
    explicitly whitelisted set of public facts and returns text that is merely *displayed* in Discord.
  * Every call is optional. If the AI is off, out of quota, slow or wrong, callers carry on exactly as before.
"""
