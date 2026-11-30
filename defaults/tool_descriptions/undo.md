Restore one path to its latest snapshot. Every tool that changes a file
snapshots it first.
Restores file/directory permission modes and symlink targets within removed
trees. Ownership, timestamps, and extended attributes are not restored; older
snapshots without modes restore content only.
{{#if patch}}
One multi-edit `patch` call is one snapshot.
{{/if}}
Each successful restore pops one snapshot. Filesystem errors retain it for
retry. Replacing a nonempty directory in place requires atomic rename
exchange support from the filesystem. An unusable snapshot (including failed
capture) is discarded with an error without changing the path. Call again
to reach an older entry. Snapshots written to a saved session survive a
restart. If a snapshot cannot be saved, the context that made the edit can
still undo it from memory.

<!--parameters-->

### path

Path whose latest snapshot should be restored.
