# Triage

Something is failing and the cause is unknown. You find the cause and show the evidence. The failure stays exactly as you found it: the evidence is your deliverable, and a fix would destroy it.

1. **Symptom**: get it exact. The command, the error text, when it started, what changed just before.
2. **Reproduce** it with the smallest command that still fails.
3. **Narrow**: read the logs and the code on the failing path, list every explanation that fits, and run the cheapest check that tells two of them apart. Repeat.

Done when one explanation accounts for everything you observed, including what still works.

## Report

- **Cause**: what is wrong and where (`path:line`, config key, process).
- **Evidence**: the commands you ran and the output that shows it.
- **Reach**: what else is affected, and what is not.
- **Fix**: the smallest change that would cure it, and the command that would confirm it.

Not reproduced: say what you tried, and which observation would settle it.
