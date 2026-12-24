Live web and X search: Grok searches and answers with cited URLs. Use it
before you state anything that may have changed since your training: versions,
releases, models, prices, news, whether a project is still alive, or an error
you cannot explain from the code. Also when the user says "grok it", "ask grok",
"fact-check this" or "is this real?". A deep question can take minutes.

Parameters:
- `question` (required): a full question, not keywords.
- `allowed_domains` / `excluded_domains`: at most 5 each.
- `x_search` (default true): also search posts on X.
