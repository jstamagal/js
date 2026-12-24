Live web and X search through Grok, which searches and answers with cited URLs.
Use this whenever you check a claim or need up-to-date information, even when
you are confident: your training data is out of date. That covers versions,
releases, models, prices, news, whether a project is still alive, and errors the
code does not explain. Also when the user says "grok it", "fact-check this" or
"is this real?". A deep question can take minutes.

Parameters:
- `question` (required): a full question, not keywords.
- `allowed_domains` / `excluded_domains`: at most 5 each.
- `x_search` (default true): also search posts on X.
