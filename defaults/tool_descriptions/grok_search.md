Web and X search through Grok: it searches itself and returns its answer with
cited URLs. Slower than other search (minutes for a deep question); best for
current facts, fact-checks, and digging up obscure repos.

Use it whenever the user names Grok: "grok it", "grok this", "@grok is this
true", "ask grok", "what does grok say", "grok, explain this"; and for
"fact-check this", "is this real?", "is this true?".

Parameters:
- `question` (required): a full question, not keywords.
- `allowed_domains` / `excluded_domains`: at most 5 each.
- `x_search` (default true): also search posts on X.
